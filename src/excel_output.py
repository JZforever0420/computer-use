"""Create new, verified reports in a private Microsoft Excel instance.

No open workbook is modified. Only literal values are accepted. Publication
uses a same-directory non-overwriting rename on Windows.
"""

from __future__ import annotations

import math
import os
import re
import tempfile
from datetime import date
from pathlib import Path

Cell = str | int | float


def output_path(folder: Path, filename: str, *, suffix: str = ".xlsx") -> Path:
    if suffix not in (".xlsx", ".pptx"):
        raise ValueError("Unsupported document type")
    name = filename.removesuffix(suffix)
    if (
        not re.fullmatch(r"[\w -]{1,80}", name)
        or name != name.strip()
        or re.fullmatch(r"(?i)con|prn|aux|nul|com\d|lpt\d", name)
    ):
        raise ValueError("Supply a simple name with no folders or extension")
    dest = folder.resolve() / (name + suffix)
    if dest.exists():
        raise FileExistsError(f"{dest.name} already exists. Pick another name.")
    return dest


def normalize(value):
    if isinstance(value, str):
        if len(value) > 400 or any(ord(c) < 32 for c in value):
            raise ValueError("Cell must be plain text up to 400 characters")
        if value.lstrip().startswith(("=", "+", "-", "@")):
            raise ValueError("Formula-like text rejected. Use typed numbers or plain text.")
        if re.fullmatch(r"\d{4}-\d\d-\d\d", value):
            day = date.fromisoformat(value)
            if day >= date(1900, 3, 1):
                return (day - date(1899, 12, 30)).days, "yyyy-mm-dd"
        return value or None, "@"
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(value)
        or abs(value) >= 1e15
    ):
        raise ValueError("Use finite numbers or text identifiers")
    return value, "General"


def validate(headers, rows):
    if not (1 <= len(rows) <= 200 and 1 <= len(headers) <= 16):
        raise ValueError("Use 1..200 rows and 1..16 columns")
    if len(set(headers)) != len(headers) or any(not h.strip() or len(h) > 60 for h in headers):
        raise ValueError("Use distinct non-empty headers")
    for h in headers:
        normalize(h)
    if any(len(row) != len(headers) for row in rows):
        raise ValueError("Each row must have exactly one value per header")
    return [[normalize(v) for v in row] for row in rows]


def _rgb(s):
    return int.from_bytes(bytes.fromhex(s), "little")


def with_difference(headers, data, difference):
    """Generate one safe relative subtraction formula. Model-supplied formulas stay disabled."""
    if not difference:
        return headers, data, None
    if len(difference) != 3 or len(headers) >= 16:
        raise ValueError("difference expects [left header, right header, new header]")
    left, right, name = difference
    if (
        left == right
        or left not in headers
        or right not in headers
        or name in headers
        or not name.strip()
    ):
        raise ValueError("Supply two distinct existing headers and one new header")
    normalize(name)
    a, b = headers.index(left), headers.index(right)
    output = []
    for row in data:
        x, xf = row[a]
        y, yf = row[b]
        if xf != yf or xf not in ("General", "yyyy-mm-dd") or x is None or y is None:
            raise ValueError("Subtraction needs two date columns or two numeric columns")
        output.append([*row, (x - y, "General")])
    return [*headers, name], output, f"=RC{a + 1}-RC{b + 1}"


def _populate(ws, title, headers, data, sources, guard, formula=None):
    n = len(headers)
    last = len(data) + 3

    def area(r1, c1, r2, c2):
        return ws.Range(ws.Cells(r1, c1), ws.Cells(r2, c2))

    ws.Name = "资料"
    all_cells = area(1, 1, last + len(sources) + 1, n)
    all_cells.Font.Name = "Microsoft YaHei UI"
    all_cells.Font.Size = 10
    all_cells.VerticalAlignment = -4108
    all_cells.RowHeight = 23
    all_cells.Font.Color = _rgb("203B45")
    top = area(1, 1, 1, n)
    if n > 1:
        top.Merge()
    top.NumberFormat = "@"
    ws.Cells(1, 1).Value2 = title
    top.Font.Size = 16
    top.Font.Bold = True
    top.Font.Color = _rgb("FFFFFF")
    top.Interior.Color = _rgb("153E49")
    top.RowHeight = 36
    top.IndentLevel = 1
    area(2, 1, 2, n).RowHeight = 6
    head = area(3, 1, 3, n)
    head.NumberFormat = "@"
    head.Value2 = (tuple(headers),)
    head.Font.Bold = True
    head.Font.Color = _rgb("FFFFFF")
    head.Interior.Color = _rgb("137968")
    head.RowHeight = 27
    body = area(4, 1, last, n)
    body.NumberFormat = "@"
    formats = {}
    for j in range(n):
        vals = [row[j] for row in data]
        kinds = {k for _, k in vals}
        if len(kinds) == 1:
            area(4, j + 1, last, j + 1).NumberFormat = vals[0][1]
        else:
            for i, (_, fmt) in enumerate(vals, 4):
                if fmt != "@":
                    formats[(i, j + 1)] = fmt
    for rc, fmt in formats.items():
        ws.Cells(*rc).NumberFormat = fmt
    guard()
    matrix = tuple(tuple(v for v, _ in row) for row in data)
    body.Value2 = matrix
    if formula:
        results = area(4, n, last, n)
        results.NumberFormat = "General"
        results.FormulaR1C1 = formula
        results.Calculate()
    for j in range(n):
        if all(row[j][1] == "yyyy-mm-dd" for row in data):
            area(4, j + 1, last, j + 1).HorizontalAlignment = -4108
    for i in range(4, last + 1, 2):
        area(i, 1, i, n).Interior.Color = _rgb("EAF4F1")
    area(3, 1, last, n).AutoFilter()
    for i in range(1, n + 1):
        c = ws.Columns(i)
        c.AutoFit()
        c.ColumnWidth = min(64, max(17, float(c.ColumnWidth) + 4))
    if n < 3:
        ws.Columns(1).ColumnWidth = max(float(ws.Columns(1).ColumnWidth), 42)
    body.WrapText = True
    body.Rows.AutoFit()
    for i in range(4, last + 1):
        ws.Rows(i).RowHeight = max(ws.Rows(i).RowHeight, 22)
    for i, url in enumerate(sources, last + 2):
        ref = area(i, 1, i, n)
        if n > 1:
            ref.Merge()
        ref.NumberFormat = "@"
        ws.Cells(i, 1).Value2 = f"来源 {i - last - 1}    {url}"
        ref.Font.Color = _rgb("215A77")
        ref.Font.Size = 9
        ref.Interior.Color = _rgb("F1F5F7")
        ref.WrapText = True
        ref.RowHeight = 32
    ws.Application.ActiveWindow.SplitRow = 3
    ws.Application.ActiveWindow.FreezePanes = True
    ws.Application.ActiveWindow.DisplayGridlines = False
    ws.Cells(1, 1).Select()
    return matrix


def _verify(ws, headers, matrix, formula=None):
    expected = (tuple(headers),) + matrix
    block = ws.Range(ws.Cells(3, 1), ws.Cells(len(expected) + 2, len(headers)))
    plain = ws.Range(ws.Cells(3, 1), ws.Cells(len(expected) + 2, len(headers) - int(bool(formula))))
    if plain.HasFormula not in (False, 0):
        raise ValueError("Unexpected formulas. No export published.")
    if formula:
        for i in range(4, len(expected) + 3):
            if ws.Cells(i, len(headers)).FormulaR1C1 != formula:
                raise ValueError("Calculated column changed")
    actual = block.Value2
    for i, row in enumerate(expected):
        for j, value in enumerate(row):
            if actual[i][j] != value:
                raise ValueError(f"Excel readback mismatch at row {i + 3}, column {j + 1}")


def write_report(folder, filename, title, headers, rows, sources, guard, difference=None):
    if os.name != "nt":
        raise RuntimeError("Native workbook export requires Windows and Microsoft Excel")
    import win32process
    from win32com.client import DispatchEx

    dest = output_path(folder, filename)
    data = validate(headers, rows)
    headers, data, formula = with_difference(headers, data, difference)
    normalize(title)
    if not title.strip() or len(title) > 72:
        raise ValueError("Title must be 1..72 characters")
    folder.mkdir(parents=True, exist_ok=True)
    guard()
    app = DispatchEx("Excel.Application")
    book = None
    try:
        app.Visible = True
        pid = win32process.GetWindowThreadProcessId(app.Hwnd)[1]
        book = app.Workbooks.Add(-4167)
        matrix = _populate(book.Worksheets(1), title, headers, data, sources, guard, formula)
        _verify(book.Worksheets(1), headers, matrix, formula)
        guard()
        with tempfile.TemporaryDirectory(dir=folder) as tmp:
            export = Path(tmp) / dest.name
            book.SaveAs(str(export.resolve()), FileFormat=51)
            book.Close(SaveChanges=False)
            book = None
            guard()
            book = app.Workbooks.Open(str(export.resolve()), UpdateLinks=0, ReadOnly=True)
            _verify(book.Worksheets(1), headers, matrix, formula)
            book.Close(SaveChanges=False)
            book = None
            guard()
            export.rename(dest)
        return dest, pid
    finally:
        if book is not None:
            book.Close(SaveChanges=False)
        if app.Workbooks.Count == 0:
            app.Quit()
        # Pywin32 can retain range dispatch objects via cycles in a long-lived
        # MCP process. Drop the automation references before the next request.
        import gc

        del book, app
        gc.collect()
