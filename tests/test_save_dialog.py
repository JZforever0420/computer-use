"""No UI dependencies: simulate the native hierarchy and messages entirely in memory."""

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from src import save_dialog as sd


@pytest.mark.parametrize(
    "value",
    [
        "file.txt",
        "X:name.txt",
        r"\name.txt",
        r"\\host\share\name.txt",
        r"\\?\X:\docs\name.txt",
        r"\\.\pipe\test",
        r"X:\docs\aux.log",
        r"X:\docs\report:ads.txt",
        r"X:\docs\..\report.txt",
        r"X:\docs\file*txt",
        r"X:\docs\report.txt.",
        r"X:\folder.\report.txt",
        r"X:\docs\plain",
        r"X:\%TEMP%\test.docx",
        r"X:\foo\nul .txt",
    ],
)
def test_invalid_destination(value):
    with pytest.raises(ValueError):
        sd._filename(value)


def test_reject_network_drive_before_access(monkeypatch):
    monkeypatch.setattr(sd, "os", SimpleNamespace(name="nt"))
    monkeypatch.setitem(sys.modules, "win32file", SimpleNamespace(GetDriveType=lambda p: 4))
    with pytest.raises(ValueError, match="non-local"):
        sd._destination(r"X:\docs\new.txt")


class Dialog:
    """101 is the dialog, 105 is a decoy search edit with the same ID."""

    def __init__(self):
        self.foreground = 101
        self.title = "另存为"
        self.caption = "保存(&S)"
        self.classes = {101: "#32770", 102: "Button", 103: "Edit", 104: "ComboBox", 105: "Edit"}
        self.parents = {102: 101, 103: 104, 104: 101, 105: 101}
        self.ids = {102: 1, 103: 1001, 104: 0x47C, 105: 1001}
        self.closed = False
        self.name = ""
        self.clicks = 0
        self.checks = []
        self.tick = 0
        self.on_save = lambda: None
        self.on_wait = lambda: None
        self.style = 0
        self.readback = None

    def wait(self, seconds):
        self.tick += seconds
        if seconds:
            self.on_wait()

    def send(self, hwnd, msg, wp=0, lp=None):
        if msg == 12:
            assert hwnd == 103
            self.name = lp.value
            return 1
        if msg == 13:
            assert hwnd in (102, 103)
            lp.value = self.caption if hwnd == 102 else self.readback or self.name
            return len(lp.value)
        assert hwnd == 102 and msg == 245
        self.clicks += 1
        self.on_save()
        return 0


@pytest.fixture
def fake(tmp_path, monkeypatch):
    d = Dialog()
    backend = SimpleNamespace(
        binding=(100, 45),
        check_access=lambda kind, h: d.checks.append((kind, h)),
        _auto=SimpleNamespace(ControlFromHandle=lambda hwnd: None),
    )
    d.agent = SimpleNamespace(backend=backend, _wait=d.wait)
    d.dest = tmp_path / "中文 文档🚲.txt"
    gui = SimpleNamespace(
        GetForegroundWindow=lambda: d.foreground,
        GetClassName=d.classes.get,
        GetAncestor=lambda h, k: 100,
        GetWindowText=lambda h: d.title,
        GetDlgItem=lambda h, i: 102,
        GetDlgCtrlID=d.ids.get,
        GetParent=d.parents.get,
        EnumChildWindows=lambda h, fn, _: [fn(c, None) for c in d.parents],
        IsWindow=lambda h: not d.closed,
        IsWindowVisible=lambda h: not d.closed,
        IsWindowEnabled=lambda h: True,
        IsChild=lambda p, h: h in d.parents,
        GetWindowLong=lambda h, i: d.style,
    )
    monkeypatch.setitem(sys.modules, "win32gui", gui)
    monkeypatch.setitem(
        sys.modules,
        "win32con",
        SimpleNamespace(
            GA_ROOTOWNER=3,
            IDOK=1,
            WM_GETTEXT=13,
            WM_SETTEXT=12,
            BM_CLICK=245,
            GWL_STYLE=-16,
            ES_PASSWORD=32,
            ES_READONLY=2048,
        ),
    )
    monkeypatch.setitem(
        sys.modules, "win32process", SimpleNamespace(GetWindowThreadProcessId=lambda h: (1, 45))
    )
    monkeypatch.setattr(sd._SaveDialog, "_send", lambda self, *args: d.send(*args))
    monkeypatch.setattr(sd, "time", SimpleNamespace(monotonic=lambda: d.tick))
    monkeypatch.setattr(sd, "_destination", Path)
    return d


@pytest.mark.parametrize("layout", ["explorer", "legacy", "uia"])
def test_only_verified_filename_and_one_click_on_disk(fake, layout):
    d = fake
    if layout == "legacy":
        d.title, d.caption = "Save As", "&Save"
        d.ids[103] = 0x480
        d.parents[103] = 101
    if layout == "uia":
        d.ids[104] = 3
        host = SimpleNamespace(NativeWindowHandle=104, AutomationId="FileNameControlHost")
        edit = SimpleNamespace(
            NativeWindowHandle=103, AutomationId="1001", GetParentControl=lambda: host
        )
        d.agent.backend._auto.ControlFromHandle = lambda h: edit if h == 103 else None

    def save():
        assert d.name == str(d.dest)
        d.closed = True
        d.dest.write_bytes(b"data")

    d.on_save = save
    result = sd.save_as(d.agent, str(d.dest))
    assert result.startswith("executed: saved") and "4 bytes" in result and str(d.dest) in result
    assert d.checks == [("read", 101), ("control", 101)] and d.clicks == 1


@pytest.mark.parametrize(
    "case",
    [
        "ordinary",
        "open",
        "wrong_button",
        "wrong_edit",
        "duplicate",
        "readonly",
        "password",
        "changed",
        "partial",
        "unrelated",
        "cancel",
    ],
)
def test_never_dispatch_an_ambiguous_or_changed_dialog(fake, case):
    d = fake
    if case == "ordinary":
        d.classes[101] = "App"
    elif case == "open":
        d.title = "打开"
    elif case == "wrong_button":
        d.caption = "打开"
    elif case == "wrong_edit":
        d.ids[104] = 0
    elif case == "duplicate":
        d.parents[105] = 104
    elif case == "readonly":
        d.style = 2048
    elif case == "password":
        d.style = 32
    elif case == "changed":
        d.on_wait = lambda: setattr(d, "foreground", 300)
    elif case == "partial":
        d.readback = "clipped"
    elif case == "unrelated":
        d.agent.backend.binding = (107, 45)
    elif case == "cancel":

        def stop():
            raise InterruptedError

        d.on_wait = stop
    with pytest.raises((ValueError, RuntimeError, InterruptedError)):
        sd.save_as(d.agent, str(d.dest))
    assert d.clicks == 0 and not d.dest.exists()


@pytest.mark.parametrize("race", [False, True])
def test_no_overwrite_even_if_file_appears_after_fill(fake, race):
    d = fake

    def existing():
        d.dest.write_bytes(b"existing")

    if race:
        d.on_wait = existing
    else:
        existing()
    with pytest.raises(FileExistsError):
        sd.save_as(d.agent, str(d.dest))
    assert d.dest.read_bytes() == b"existing" and d.clicks == 0
    assert bool(d.name) == race


@pytest.mark.parametrize("after_timeout", [True, False])
def test_uncertain_ack_does_not_retry_or_accept_dialog(fake, after_timeout):
    d = fake

    def save():
        if after_timeout:
            d.closed = True
            d.dest.write_bytes(b"saved")
        raise TimeoutError

    d.on_save = save
    result = sd.save_as(d.agent, str(d.dest))
    assert result.startswith("executed:" if after_timeout else "UNVERIFIED:")
    assert d.clicks == 1 and d.tick < 9


def test_stop_while_checking_disk_is_not_a_failed_or_repeatable_click(fake):
    d = fake

    def stop_after_click():
        if d.clicks:
            raise InterruptedError

    d.on_wait = stop_after_click
    assert sd.save_as(d.agent, str(d.dest)).startswith("UNVERIFIED:")
    assert d.clicks == 1


def test_readback_precedes_final_no_overwrite_check(fake, monkeypatch):
    d = fake
    original = sd._SaveDialog.verify_name

    def racing_file(dialog, name):
        original(dialog, name)
        d.dest.write_bytes(b"external writer")

    monkeypatch.setattr(sd._SaveDialog, "verify_name", racing_file)
    with pytest.raises(FileExistsError):
        sd.save_as(d.agent, str(d.dest))
    assert d.clicks == 0 and d.dest.read_bytes() == b"external writer"


def _image_bytes(fmt):
    from io import BytesIO

    from PIL import Image

    buf = BytesIO()
    Image.new("RGB", (32, 32), "orange").save(buf, format=fmt)
    return buf.getvalue()


@pytest.mark.parametrize(
    ("ext", "fmt"),
    [
        ("png", "PNG"),
        ("jpg", "JPEG"),
        ("JPEG", "JPEG"),
        ("gif", "GIF"),
        ("bmp", "BMP"),
        ("webp", "WEBP"),
        ("tiff", "TIFF"),
        ("ico", "ICO"),
    ],
)
def test_image_matches_extension_and_decodes_all_bytes(tmp_path, ext, fmt):
    dest = tmp_path / f"fixture.{ext}"
    payload = _image_bytes(fmt)
    dest.write_bytes(payload)
    assert sd.verify_image_file(dest) is None
    dest.write_bytes(payload[:-1])
    with pytest.raises((ValueError, OSError)):
        sd.verify_image_file(str(dest))
    dest.write_bytes(_image_bytes("BMP" if fmt == "PNG" else "PNG"))
    with pytest.raises((ValueError, OSError)):
        sd.verify_image_file(dest)


@pytest.mark.parametrize("state", ["empty", "growing", "damaged", "wrong_format", "truncated"])
def test_save_must_not_acknowledge_partial_or_wrong_file(fake, state):
    if state not in ("empty", "growing"):
        fake.dest = fake.dest.with_suffix(".png")
    png = _image_bytes("PNG")

    def save():
        fake.closed = True
        fake.dest.write_bytes(
            {
                "empty": b"",
                "growing": b"0",
                "wrong_format": _image_bytes("JPEG"),
                "damaged": png[:47] + b"\xff\xff" + png[49:],
                "truncated": png[:-1],
            }[state]
        )

    def update():
        if fake.clicks and state == "growing":
            with fake.dest.open("ab") as file:
                file.write(b"1")

    fake.on_save = save
    fake.on_wait = update
    result = sd.save_as(fake.agent, str(fake.dest))
    assert result.startswith("UNVERIFIED:") and fake.clicks == 1 and fake.tick < 9


def test_delayed_png_written_in_three_phases_is_verified_only_after_completion(fake):
    fake.dest = fake.dest.with_suffix(".png")
    png = _image_bytes("PNG")

    def begin():
        fake.closed = True
        fake.dest.write_bytes(b"")

    def update():
        if fake.clicks and 0.8 < fake.tick < 1:
            fake.dest.write_bytes(png[:-6])
        if fake.clicks and 2 < fake.tick < 2.2:
            fake.dest.write_bytes(png)

    fake.on_save = begin
    fake.on_wait = update
    result = sd.save_as(fake.agent, str(fake.dest))
    assert result.startswith("executed: saved") and f"{len(png)} bytes" in result
    assert fake.tick >= 2.48 and fake.clicks == 1


@pytest.mark.skipif(sys.platform != "win32", reason="Win32 file sharing semantics")
def test_reader_cannot_claim_completion_while_writer_open(fake):
    writer = []

    def start():
        fake.closed = True
        stream = fake.dest.open("wb")
        stream.write(b"paused")
        stream.flush()
        writer.append(stream)

    fake.on_save = start
    try:
        assert sd.save_as(fake.agent, str(fake.dest)).startswith("UNVERIFIED:")
    finally:
        for stream in writer:
            stream.close()


def test_image_budgets_and_nonimage_skip(tmp_path, monkeypatch):
    assert sd.verify_image_file(tmp_path / "plain.txt") is None
    dest = tmp_path / "small.png"
    dest.write_bytes(_image_bytes("PNG"))
    monkeypatch.setattr(sd, "_MAX_IMAGE_PIXELS", 32)
    with pytest.raises(ValueError):
        sd.verify_image_file(dest)
    monkeypatch.setattr(sd, "_MAX_IMAGE_BYTES", 4)
    with pytest.raises(ValueError):
        sd.verify_image_file(dest)
