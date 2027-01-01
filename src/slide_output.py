"""Portable editable PPTX diagrams and charts from a verified, short-lived table.

Only created files can be published or sent to a viewer. No document paths, macros,
external templates, formulas or application-specific screen positions are accepted.
"""

from __future__ import annotations

import os
import secrets
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field

from .excel_output import normalize, output_path, validate, with_difference


class Page(BaseModel, extra="forbid"):
    kind: Literal["column", "bar", "line", "flow"]
    title: str = Field(min_length=1, max_length=48)
    category: str = Field(
        default="", description="Chart label column, or ordered flow column"
    )
    value: str = Field(default="", description="Numeric column for a chart only")
    nodes: list[str] = Field(default_factory=list, max_length=6)
    note: str = Field(default="", max_length=96)


@dataclass(frozen=True)
class Report:
    ref: str
    headers: tuple
    rows: tuple

    @classmethod
    def snapshot(cls, headers, rows, difference=None):
        # Excel's readback already checked every cell against this exact matrix.
        names, matrix, _ = with_difference(headers, validate(headers, rows), difference)
        records = []
        for raw, typed in zip(rows, matrix, strict=True):
            record = list(raw)
            if difference:
                record.append(typed[-1][0])
            records.append(tuple(record))
        return cls(secrets.token_hex(6), tuple(names), tuple(records))

    def column(self, name):
        if name not in self.headers:
            raise ValueError(f"Choose an exact header from {self.headers!r}")
        idx = self.headers.index(name)
        return [row[idx] for row in self.rows]


def _labels(page, table):
    if not page.title.strip() or any(ord(c) < 32 for c in page.title + page.note):
        raise ValueError("Use single-line slide text")
    flow = page.kind == "flow"
    if flow:
        if page.value or bool(page.nodes) == bool(page.category):
            raise ValueError("Flow needs either nodes or category, with no value")
    elif (
        page.nodes or not page.category or not page.value or page.category == page.value
    ):
        raise ValueError(
            "For each chart set category to a label header and value to a different "
            "numeric header. For flow use ordered nodes or category only."
        )
    if page.category and table is None:
        raise ValueError("Use the table_ref returned by excel")
    labels = page.nodes or [str(v) for v in table.column(page.category)]
    if not (2 if flow else 1) <= len(labels) <= (6 if flow else 16):
        raise ValueError("Use 2..6 flow steps or 1..16 chart categories")
    for label in labels:
        normalize(label)
        if not label.strip() or len(label) > 24:
            raise ValueError("Use short, nonempty labels (up to 24 characters)")
    if flow:
        return labels, []
    values = table.column(page.value)
    if any(type(v) not in (int, float) for v in values):
        raise ValueError("Chart values must all be numeric cells")
    if len(set(labels)) != len(labels):
        raise ValueError("Choose a distinct category for each chart row")
    return labels, values


def _text(box, value, size, color, *, center=False, bold=False):
    from pptx.dml.color import RGBColor
    from pptx.enum.text import MSO_ANCHOR, PP_ALIGN
    from pptx.util import Pt

    tf = box.text_frame
    tf.clear()
    tf.margin_left = tf.margin_right = Pt(6)
    tf.margin_top = tf.margin_bottom = Pt(2)
    tf.word_wrap = True
    tf.vertical_anchor = MSO_ANCHOR.MIDDLE
    p = tf.paragraphs[0]
    p.alignment = PP_ALIGN.CENTER if center else PP_ALIGN.LEFT
    p.text = value
    p.font.name = "Microsoft YaHei UI"
    p.font.size = Pt(size)
    p.font.bold = bold
    p.font.color.rgb = RGBColor.from_string(color)


def _flow(shapes, labels):
    from pptx.dml.color import RGBColor
    from pptx.enum.shapes import MSO_CONNECTOR, MSO_SHAPE
    from pptx.oxml.xmlchemy import OxmlElement
    from pptx.util import Pt

    gap = 40
    width = (868 - gap * (len(labels) - 1)) / len(labels)
    previous = None
    for index, label in enumerate(labels):
        x = 46 + index * (width + gap)
        box = shapes.add_shape(MSO_SHAPE.RECTANGLE, Pt(x), Pt(198), Pt(width), Pt(144))
        box.name = f"Step {index + 1}"
        box.shadow.inherit = False
        box.fill.solid()
        box.fill.fore_color.rgb = RGBColor.from_string("116F6A" if index else "153E49")
        box.line.fill.background()
        _text(
            box, label, 19 if len(label) <= 10 else 14, "FFFFFF", bold=True, center=True
        )
        if previous is not None:
            line = shapes.add_connector(
                MSO_CONNECTOR.STRAIGHT, Pt(x - gap), Pt(270), Pt(x), Pt(270)
            )
            line.begin_connect(previous, 3)
            line.end_connect(box, 1)
            line.line.width = Pt(2.5)
            line.line.color.rgb = RGBColor.from_string("18776F")
            arrow = OxmlElement("a:tailEnd")
            arrow.set("type", "triangle")
            line._element.spPr.get_or_add_ln().append(arrow)
        previous = box


def _plot(shapes, page, labels, values):
    from pptx.chart.data import CategoryChartData
    from pptx.dml.color import RGBColor
    from pptx.enum.chart import XL_CHART_TYPE, XL_LABEL_POSITION
    from pptx.util import Pt

    chart_type = {
        "column": XL_CHART_TYPE.COLUMN_CLUSTERED,
        "bar": XL_CHART_TYPE.BAR_CLUSTERED,
        "line": XL_CHART_TYPE.LINE_MARKERS,
    }[page.kind]
    data = CategoryChartData()
    data.categories = labels
    data.add_series(page.value, values)
    chart = shapes.add_chart(chart_type, Pt(40), Pt(100), Pt(875), Pt(355), data).chart
    chart.has_legend = chart.has_title = False
    chart.font.size = Pt(13)
    chart.font.color.rgb = RGBColor.from_string("234957")
    series = chart.series[0]
    color = RGBColor.from_string("127A75")
    if page.kind == "line":
        series.format.line.color.rgb = color
    else:
        series.format.fill.solid()
        series.format.fill.fore_color.rgb = color
    plot = chart.plots[0]
    plot.has_data_labels = True
    plot.data_labels.position = (
        XL_LABEL_POSITION.ABOVE
        if page.kind == "line"
        else XL_LABEL_POSITION.OUTSIDE_END
    )
    plot.data_labels.font.size = Pt(14)
    plot.data_labels.font.bold = True
    plot.data_labels.show_value = True
    chart.value_axis.major_gridlines.format.line.color.rgb = RGBColor.from_string(
        "E0E9EB"
    )
    if page.kind == "bar":
        chart.category_axis.reverse_order = True


def _verify(path, pages, expected):
    from pptx import Presentation

    slides = Presentation(path).slides
    if len(slides) != len(pages):
        raise ValueError("Slide count changed")
    for slide, page, (labels, values) in zip(slides, pages, expected, strict=True):
        shapes = list(slide.shapes)
        if shapes[0].text != page.title:
            raise ValueError("Title mismatch")
        if page.kind == "flow":
            steps = [s for s in shapes if s.name.startswith("Step ")]
            links = [s for s in shapes if s._element.tag.endswith("}cxnSp")]
            if [s.text for s in steps] != labels or len(links) != len(steps) - 1:
                raise ValueError("Diagrams must have editable nodes and connectors")
            for idx, link in enumerate(links):
                xml = link._element
                if (
                    xml.xpath(".//a:stCxn/@id") != [str(steps[idx].shape_id)]
                    or xml.xpath(".//a:endCxn/@id") != [str(steps[idx + 1].shape_id)]
                    or xml.xpath(".//a:tailEnd/@type") != ["triangle"]
                ):
                    raise ValueError("Connector endpoints changed")
        else:
            (chart,) = [s.chart for s in shapes if s.has_chart]
            if (
                [c.label for c in chart.plots[0].categories] != labels
                or list(chart.series[0].values) != values
                or not chart.part.chart_workbook.xlsx_part
            ):
                raise ValueError("Chart data or embedded workbook missing")


def write_slides(
    folder: Path, filename: str, pages: list[Page], table: Report | None, guard
):
    from pptx import Presentation
    from pptx.util import Pt

    if os.name != "nt":
        raise RuntimeError("The slide export tool requires Windows")
    dest = output_path(folder, filename, suffix=".pptx")
    if not 1 <= len(pages) <= 12:
        raise ValueError("Provide 1..12 pages")
    expected = [_labels(page, table) for page in pages]
    guard()
    deck = Presentation()
    deck.slide_width, deck.slide_height = Pt(960), Pt(540)
    for n, (page, (labels, values)) in enumerate(zip(pages, expected, strict=True), 1):
        guard()
        shapes = deck.slides.add_slide(deck.slide_layouts[6]).shapes
        _text(
            shapes.add_textbox(Pt(40), Pt(14), Pt(874), Pt(76)),
            page.title,
            27 if len(page.title) <= 30 else 20,
            "153E49",
            bold=True,
        )
        if page.kind == "flow":
            _flow(shapes, labels)
        else:
            _plot(shapes, page, labels, values)
        _text(
            shapes.add_textbox(Pt(40), Pt(470), Pt(810), Pt(54)),
            page.note or page.value,
            12,
            "376674",
        )
        _text(
            shapes.add_textbox(Pt(854), Pt(470), Pt(74), Pt(54)),
            f"{n:02} / {len(pages):02}",
            11,
            "116F6A",
            center=True,
        )

    folder.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=folder) as tmp:
        export = Path(tmp) / dest.name
        deck.save(export)
        _verify(export, pages, expected)
        guard()
        # On Windows rename rejects existing destinations, including on volumes
        # that lack hard links. Only this platform registers the writer.
        export.rename(dest)
    return dest
