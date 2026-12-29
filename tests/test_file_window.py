"""Exercise Explorer path handling and selection evidence without a desktop."""

import sys
from pathlib import Path
from types import SimpleNamespace as Obj

import pytest

if sys.platform != "win32":
    pytest.skip("Windows only", allow_module_level=True)

from src import file_window as fw


@pytest.mark.parametrize(
    "raw",
    [
        r"\\host\share\sample.png",
        r"\\?\C:\file.png",
        r"\\.\pipe\foo",
        "file:///c:/file.png",
        r"C:relative.png",
        "../sample.png",
        r"C:\..\file.png",
        "C:\\file.png:stream",
        r"C:\nul.txt",
        r"C:\dir.\file.jpg",
        r"C:\sample.lnk",
        r"C:\app.url",
        r'C:\foo.png" /select,foo',
        r"c:/notes|cls",
        r"c:/test?.png",
    ],
)
def test_reject_nonlocal_devices_links_and_ambiguous_names_before_lookup(raw, monkeypatch):
    monkeypatch.setattr(fw.win32file, "GetDriveType", lambda p: pytest.fail("must not probe"))
    with pytest.raises(ValueError):
        fw._local_file(raw)


def test_reject_mapped_drive_and_intermediate_reparse_without_touching_target(monkeypatch):
    monkeypatch.setattr(fw.win32file, "GetDriveType", lambda p: fw.win32file.DRIVE_REMOTE)
    touched = []

    def attrs(path):
        touched.append(path)
        return fw.win32con.FILE_ATTRIBUTE_REPARSE_POINT

    monkeypatch.setattr(fw.win32api, "GetFileAttributes", attrs)
    with pytest.raises(ValueError, match="physical"):
        fw._local_file(r"M:\link\file.png")
    assert not touched
    monkeypatch.setattr(fw.win32file, "GetDriveType", lambda p: fw.win32file.DRIVE_FIXED)
    with pytest.raises(ValueError, match="Reparse"):
        fw._local_file(r"M:\link\file.png")
    assert touched == [r"M:\link"]


def test_treat_punctuation_as_data_not_command(monkeypatch):
    path = Path(r"C:\图像 test\drag, & $(p).png")
    calls = []

    def parse(name, context, pidl, flags, out):
        calls.append(name.value)
        pidl._obj.value = 123

    def select(pidl, count, items, flags):
        calls.append((pidl.value, count, items, flags))

    def free(pidl):
        calls.append(("free", pidl.value))

    monkeypatch.setattr(
        fw.ctypes,
        "OleDLL",
        lambda n: Obj(SHParseDisplayName=parse, SHOpenFolderAndSelectItems=select),
    )
    monkeypatch.setattr(fw.ctypes, "windll", Obj(ole32=Obj(CoTaskMemFree=free)))
    fw._open_selection(path)
    assert calls == [str(path), (123, 0, None, 0), ("free", 123)]


@pytest.fixture
def shell(monkeypatch):
    s = Obj(target=Path(r"C:\演示\File.png"), active=7, rows=[], events=[], clock=0, binding=None)
    s.selection = Obj(Count=1, Item=lambda _: Obj(Path=str(s.target)))
    s.folder = Obj(
        Self=Obj(Path=str(s.target.parent)), ParseName=lambda name: Obj(Path=str(s.target))
    )
    s.view = Obj(
        Folder=s.folder,
        SelectedItems=lambda: s.selection,
        SelectItem=lambda item, flags: s.events.append(("select", item.Path, flags)),
    )
    s.window = Obj(HWND=7, Document=s.view)
    s.rows = [s.window]
    s.item = Obj(
        ControlTypeName="ListItemControl",
        ProcessId=10,
        IsOffscreen=False,
        IsEnabled=True,
        Name="File",
        GetPattern=lambda p: Obj(IsSelected=True),
        GetRuntimeId=lambda: (100, 1),
        BoundingRectangle=Obj(left=-590, top=30, right=-390, bottom=90),
    )
    s.label = Obj(
        IsOffscreen=False,
        Name="File",
        BoundingRectangle=Obj(left=-580, top=38, right=-492, bottom=60),
        GetRuntimeId=lambda: (100, 2),
        GetParentControl=lambda: s.item,
    )
    s.auto = Obj(
        PatternId=Obj(SelectionItemPattern=1),
        ControlFromHandle=lambda h: Obj(),
        GetFocusedControl=lambda: s.item,
        WalkControl=lambda ctrl, maxDepth: [(s.label, 1)] if ctrl is s.item else [],
        ControlFromPoint=lambda x, y: s.label,
    )
    s.backend = Obj(_auto=s.auto, check_access=lambda op, h: s.events.append((op, h)))

    def bind(title):
        s.backend.binding = (s.active, 10)

    s.backend.bind_current = bind

    def native(path):
        s.events.append(("native", path))
        s.rows.append(s.window)
        s.active = 7

    def sleep(t):
        s.clock += t

    monkeypatch.setattr(fw, "time", Obj(sleep=sleep, monotonic=lambda: s.clock))
    monkeypatch.setattr(fw, "_local_file", lambda path: s.target)
    monkeypatch.setattr(fw, "Dispatch", lambda name: Obj(Windows=lambda: iter(s.rows)))
    monkeypatch.setattr(fw, "visible_target", lambda h: h == s.active)
    monkeypatch.setattr(fw, "_open_selection", native)
    monkeypatch.setattr(
        fw,
        "win32gui",
        Obj(
            FindWindow=lambda cls, n: 100,
            GetWindowText=lambda h: "演示",
            IsWindowVisible=lambda h: True,
            GetForegroundWindow=lambda: s.active,
            GetClassName=lambda h: "CabinetWClass",
            WindowFromPoint=lambda p: 11,
            GetAncestor=lambda h, mode: 7,
            IsIconic=lambda h: False,
            SetForegroundWindow=lambda h: setattr(s, "active", h),
        ),
    )
    monkeypatch.setattr(fw, "win32process", Obj(GetWindowThreadProcessId=lambda h: (1, 10)))

    def run():
        return fw.reveal_file(s.backend, str(s.target))

    s.run = run
    return s


def test_reuse_observed_folder_and_confirm_hidden_extension_and_negative_screen(shell):
    s = shell
    s.active = 3
    assert "center=(-536, 49)" in s.run()
    assert ("select", str(s.target), 29) in s.events
    assert not any(ev[0] == "native" for ev in s.events)
    assert s.backend.binding == (7, 10)


def test_native_open_if_needed(shell):
    s = shell
    s.rows.clear()
    s.active = 0
    assert "Explorer selected: File.png" in s.run()
    assert s.events.count(("native", s.target)) == 1


@pytest.mark.parametrize(
    "condition", ["wrong-path", "multi", "occluded", "unselected", "wrong-name", "other-pid"]
)
def test_unverified_never_gives_coordinates(shell, condition):
    s = shell
    if condition == "wrong-path":
        s.selection.Item = lambda _: Obj(Path=r"C:\other\File.png")
    elif condition == "multi":
        s.selection.Count = 2
    elif condition == "occluded":
        fw.win32gui.GetAncestor = lambda h, mode: 8
    elif condition == "unselected":
        s.item.GetPattern = lambda p: Obj(IsSelected=False)
    elif condition == "wrong-name":
        s.item.Name = "Other"
    elif condition == "other-pid":
        s.item.ProcessId = 13
    result = s.run()
    assert result.startswith("UNVERIFIED") and "center" not in result


def test_stop_before_selection(shell):
    def stop():
        raise InterruptedError

    with pytest.raises(InterruptedError):
        fw.reveal_file(shell.backend, str(shell.target), guard=stop)
    assert not shell.events


def test_selected_file_is_read_only(shell):
    s = shell
    s.backend.binding = (7, 10)
    assert fw.selected_file(s.backend, str(s.target)) == (-536, 49)
    assert s.events == [("read", 7)]
    assert s.active == 7 and s.backend.binding == (7, 10)


@pytest.mark.parametrize(
    "case",
    [
        "not-active",
        "other-pid",
        "occluded",
        "wrong-selection",
        "two-selected",
        "two-tabs",
        "changed",
        "different-folder",
        "gone",
        "motion",
    ],
)
def test_selected_file_never_repairs_a_failed_check(shell, monkeypatch, case):
    s = shell
    if case == "not-active":
        s.active = 3
    elif case == "other-pid":
        s.backend.binding = (7, 111)
    elif case == "occluded":
        monkeypatch.setattr(fw, "visible_target", lambda h: False)
    elif case == "wrong-selection":
        s.selection.Item = lambda _: Obj(Path=r"C:\elsewhere\File.png")
    elif case == "two-selected":
        s.selection.Count = 2
    elif case == "two-tabs":
        s.rows.append(s.window)
    elif case == "changed":
        values = iter((s.selection, Obj(Count=0)))
        s.view.SelectedItems = lambda: next(values)
    elif case == "different-folder":
        s.folder.Self.Path = r"C:\other"
    elif case == "gone":
        s.rows.clear()
    elif case == "motion":
        points = iter(((-536, 49), (-520, 49)))
        monkeypatch.setattr(fw, "_item_center", lambda *args: next(points))
    start = s.active
    with pytest.raises(RuntimeError):
        fw.selected_file(s.backend, str(s.target))
    assert s.active == start and all(event[0] == "read" for event in s.events)


def test_selected_file_preserves_permission_denial(shell):
    def deny(op, hwnd):
        raise PermissionError("denied")

    shell.backend.check_access = deny
    with pytest.raises(PermissionError):
        fw.selected_file(shell.backend, str(shell.target))
    assert not shell.events
