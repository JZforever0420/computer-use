"""Open or reuse the exact owner's standard Windows Save As dialog."""

from __future__ import annotations

import ctypes
import os
import re
import stat
import time
from pathlib import Path, PureWindowsPath

# Dialog captions and buttons are checked in pairs. The class, control IDs,
# ancestry and editability checks still apply even when the captions match.
_CAPTIONS = {
    "save as": "save",
    "save file as": "save",
    "save image as": "save",
    "另存为": "保存",
    "文件另存为": "保存",
    "另存图片为": "保存",
    "图片另存为": "保存",
    "图像另存为": "保存",
    "网页另存为": "保存",
    "另存新檔": "存檔",
    "另存新档": "存档",
    "另存為": "儲存",
    "speichern unter": "speichern",
    "guardar como": "guardar",
    "enregistrer sous": "enregistrer",
    "名前を付けて保存": "保存",
}


def _caption(label):
    return re.sub(r"[(（]&?\w[)）]", "", label).replace("&", "").strip(" :：….").casefold()


class _PendingInput(RuntimeError):
    """Only an incomplete edit or a temporarily disabled Save button may be polled."""


def _filename(path: str) -> PureWindowsPath:
    p = PureWindowsPath(path)
    if (
        path.endswith(("/", "\\"))
        or not p.is_absolute()
        or not re.fullmatch("[a-zA-Z]:", p.drive)
        or not p.suffix
    ):
        raise ValueError("Use an absolute local file path with an explicit extension")
    for part in p.parts[1:]:
        if (
            part.rstrip(". ") != part
            or re.search(r'[<>:"|?*\x00-\x1f]|%[^%]+%', part)
            or re.fullmatch(
                r"(?i)con|prn|aux|nul|conin\$|conout\$|(?:lpt|com)[0-9¹²³]",
                part.split(".")[0].rstrip(),
            )
        ):
            raise ValueError("Invalid or reserved file path component")
    return p


def _check_folder(dest: Path):
    for parent in reversed(dest.parents):
        info = parent.lstat()
        if (
            not stat.S_ISDIR(info.st_mode)
            or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
        ):
            raise ValueError("Use an existing directory without symlinks or junctions")


def _require_new(dest: Path):
    _check_folder(dest)
    try:
        dest.lstat()
    except FileNotFoundError:
        return
    raise FileExistsError("Save refused. Choose a new filename.")


def _destination(path: str) -> Path:
    p = _filename(path)
    if os.name != "nt":
        raise RuntimeError("Save As requires Windows")
    import win32file

    if win32file.GetDriveType(p.anchor) not in (2, 3, 6):  # removable, fixed, RAM
        raise ValueError("Mapped and non-local drives are unsupported")
    return Path(p)


def _format_index(options, selected, suffix):
    ext = suffix.casefold().removeprefix(".")
    groups = [{"jpg", "jpeg", "jpe", "jfif"}, {"tif", "tiff"}, {"htm", "html"}]
    variants = next((group for group in groups if ext in group), {ext})
    entries = []
    for option in options:
        label = option.casefold()
        explicit = set(re.findall(r"\*\.([a-z0-9]+)(?![a-z0-9])", label))
        # Localized selectors can say "PNG 图片" or "JPEG 图像（.jpg）".
        # Prefer explicit extensions over the human-readable label.
        if not explicit and "*.*" not in label:
            explicit = set(
                re.findall(
                    r"(?<![a-z0-9])(png|jpe?g|jfif|gif|tiff?|bmp|webp|heic|heif|avif|ico|svg)(?![a-z0-9])",
                    label,
                )
            )
        entries.append(explicit)
    matches = [i for i, extensions in enumerate(entries) if variants & extensions]
    if selected in matches:
        return selected
    if len(matches) == 1:
        return matches[0]
    if matches:
        raise ValueError("Multiple matching file types. Select the desired format first.")
    if 0 <= selected < len(options) and "*.*" in options[selected]:
        return None
    if any(entries) or suffix.casefold() in _IMAGE_TYPES:
        raise ValueError(f"No matching save format for .{ext}. Select the right format first.")
    return None


def _format_index_matches(current, suffix):
    try:
        return _format_index([current], 0, suffix) == 0
    except ValueError:
        return False


class _SaveDialog:
    def __init__(self, backend):
        import win32con
        import win32gui
        import win32process

        self.g = win32gui
        self.c = win32con
        self.identity = win32process.GetWindowThreadProcessId
        self.hwnd = self.g.GetForegroundWindow()
        if not self.hwnd or self.g.GetClassName(self.hwnd) != "#32770":
            raise ValueError(
                "No standard Save As dialog in front. No save requested by this dialog handler. Inspect the active UI for custom export or save options."
            )
        self.owner = self.identity(self.hwnd)
        binding = getattr(backend, "binding", None)
        if binding and (
            self.owner[1] != binding[1]
            or binding[0] not in (self.hwnd, self.g.GetAncestor(self.hwnd, self.c.GA_ROOTOWNER))
        ):
            raise RuntimeError("Save As does not belong to the selected window")
        backend.check_access("read", self.hwnd)
        backend.check_access("control", self.hwnd)
        self.auto = backend._auto
        self.title = _caption(self.g.GetWindowText(self.hwnd))
        self._guard()
        self.button = self.g.GetDlgItem(self.hwnd, self.c.IDOK)
        if not self.button:
            raise ValueError("Missing native save button")
        edits = []

        def consider(hwnd, _):
            if (
                self.g.GetClassName(hwnd) == "Edit"
                and self.g.IsWindowVisible(hwnd)
                and self._filename_edit(hwnd)
            ):
                edits.append(hwnd)

        self.g.EnumChildWindows(self.hwnd, consider, None)
        if len(edits) != 1:
            raise ValueError("No unique standard filename edit")
        self.edit = edits[0]
        self.check()

    def _guard(self):
        g, h = self.g, self.hwnd
        if (
            g.GetForegroundWindow() != h
            or self.identity(h) != self.owner
            or g.GetClassName(h) != "#32770"
            or not g.IsWindowVisible(h)
            or not g.IsWindowEnabled(h)
            or self.title not in _CAPTIONS
            or _caption(g.GetWindowText(h)) != self.title
        ):
            raise RuntimeError("Not an active standard Save As dialog")

    def _filename_edit(self, hwnd):
        g = self.g
        # edt1 is the legacy filename edit. Explorer-style dialogs put
        # their edit inside cmb13 or FileNameControlHost. Search/address
        # edits can also have ID 1001, so that ID alone is never enough.
        if g.GetDlgCtrlID(hwnd) == 0x480 and g.GetParent(hwnd) == self.hwnd:
            return True
        parent = g.GetParent(hwnd)
        for _ in range(5):
            if not parent or parent == self.hwnd:
                break
            if (
                g.GetClassName(parent) in ("ComboBox", "ComboBoxEx32")
                and g.GetDlgCtrlID(parent) == 0x47C
            ):
                return True
            parent = g.GetParent(parent)
        control = self.auto.ControlFromHandle(hwnd)
        for _ in range(5):
            if control is None or control.NativeWindowHandle == self.hwnd:
                break
            if control.AutomationId == "FileNameControlHost":
                return True
            control = control.GetParentControl()
        return False

    def _send(self, hwnd, msg, wp=0, lp=None):
        result = ctypes.c_size_t()
        ok = ctypes.windll.user32.SendMessageTimeoutW(
            ctypes.c_void_p(hwnd),
            msg,
            wp,
            lp,
            self.c.SMTO_ABORTIFHUNG | self.c.SMTO_BLOCK,
            500,
            ctypes.byref(result),
        )
        if not ok:
            raise TimeoutError("Native dialog did not acknowledge message")
        return result.value

    def _text(self, hwnd, size):
        buf = ctypes.create_unicode_buffer(size)
        self._send(hwnd, self.c.WM_GETTEXT, size, buf)
        return buf.value

    def check(self, ready=False):
        self._guard()
        g, c = self.g, self.c
        for h in (self.button, self.edit):
            if (
                not g.IsChild(self.hwnd, h)
                or self.identity(h)[1] != self.owner[1]
                or not g.IsWindowVisible(h)
            ):
                raise RuntimeError("Save dialog controls changed")
        if (
            g.GetClassName(self.button) != "Button"
            or g.GetDlgCtrlID(self.button) != c.IDOK
            or _caption(self._text(self.button, 128)) != _CAPTIONS[self.title]
        ):
            raise RuntimeError("Unrecognized or unavailable Save button")
        if ready and not g.IsWindowEnabled(self.button):
            raise _PendingInput("Save button not ready. Nothing saved.")
        if (
            g.GetClassName(self.edit) != "Edit"
            or not self._filename_edit(self.edit)
            or not g.IsWindowEnabled(self.edit)
            or g.GetWindowLong(self.edit, c.GWL_STYLE) & (c.ES_PASSWORD | c.ES_READONLY)
        ):
            raise RuntimeError("Filename edit unavailable")
        self._guard()

    def _type_host(self):
        # Modern Windows common dialogs expose a DirectUI combo with this
        # AutomationId instead of a classic HWND with ID cmb1.
        from collections import deque

        root = self.auto.ControlFromHandle(self.hwnd)
        if root is None or not hasattr(self.auto, "WalkControl"):
            return None

        def candidates():
            if not hasattr(root, "GetChildren"):
                yield from self.auto.WalkControl(root, maxDepth=10)
                return
            # Traverse the dialog chrome first. Thousands of file names in
            # a Shell list must not exhaust the search before the type combo.
            queue = deque([(root, 0)])
            while queue:
                node, depth = queue.popleft()
                yield node, depth
                if depth < 10 and node.ControlTypeName not in {
                    "ListControl",
                    "ListItemControl",
                    "TreeControl",
                    "DataGridControl",
                    "DataItemControl",
                    "ButtonControl",
                    "TextControl",
                    "EditControl",
                    "ComboBoxControl",
                    "DocumentControl",
                }:
                    queue.extend((child, depth + 1) for child in node.GetChildren())

        for control, _ in candidates():
            if (
                control.ControlTypeName == "ComboBoxControl"
                and control.AutomationId == "FileTypeControlHost"
                and not control.IsOffscreen
            ):
                if control.ProcessId != self.owner[1] or not control.IsEnabled:
                    raise RuntimeError("File type control unavailable")
                return control
        return None

    def _selected_format(self, host):
        value = host.GetPattern(self.auto.PatternId.ValuePattern)
        if value and value.Value:
            return value.Value
        pattern = host.GetPattern(self.auto.PatternId.SelectionPattern)
        items = pattern.GetSelection() if pattern else []
        if len(items) == 1:
            return items[0].Name
        texts = [child.Name for child in host.GetChildren() if "*." in child.Name]
        return texts[0] if len(texts) == 1 else ""

    def _choose_uia_format(self, host, suffix):
        self._guard()
        current = self._selected_format(host)
        if current and _format_index_matches(current, suffix):
            return host, current
        expand = host.GetPattern(self.auto.PatternId.ExpandCollapsePattern)
        if not expand:
            raise ValueError("Inspect the format selector and select the file type first")
        expand.Expand(waitTime=0.12)
        try:
            items = [
                ctrl
                for ctrl, _ in self.auto.WalkControl(host, maxDepth=4)
                if ctrl.ControlTypeName == "ListItemControl" and ctrl.ProcessId == self.owner[1]
            ]
            names = [item.Name for item in items]
            if not names:
                raise ValueError("No readable file type choices. Choose the format first.")
            selected = names.index(current) if current in names else len(names)
            i = _format_index(names, selected, suffix)
            if i is None:
                if current and "*.*" in current:
                    return host, current
                if current and "*." not in current:
                    return None
                raise ValueError("No unique extension to select")
            select = items[i].GetPattern(self.auto.PatternId.SelectionItemPattern)
            if not select:
                raise ValueError("This file type cannot be selected through UI Automation")
            self._guard()
            select.Select(waitTime=0.12)
        finally:
            if expand.ExpandCollapseState == 1:
                expand.Collapse(waitTime=0.08)
        self._guard()
        if self._selected_format(host) != names[i]:
            raise RuntimeError("File type selection not confirmed; verify before saving")
        return host, names[i]

    def choose_format(self, suffix):
        """Match the dialog's file type, not only the text in its name field."""
        self.check()
        host = self._type_host()
        if host is not None:
            return self._choose_uia_format(host, suffix)
        choices = []

        def visit(hwnd, _):
            if (
                self.g.GetClassName(hwnd) == "ComboBox"
                and self.g.IsWindowVisible(hwnd)
                and self.g.GetDlgCtrlID(hwnd) == 0x470
            ):
                choices.append(hwnd)

        self.g.EnumChildWindows(self.hwnd, visit, None)
        if not choices:
            return None
        if len(choices) != 1:
            raise ValueError("Multiple format selectors. Inspect the Save As dialog.")
        box = choices[0]
        count = self._send(box, 0x0146)  # CB_GETCOUNT
        if not 0 < count <= 512:
            raise ValueError("Cannot read the format list")
        options = []
        for i in range(count):
            if not 0 < self._send(box, 0x0149, i) <= 4095:
                raise ValueError("Cannot read file type")
            value = ctypes.create_unicode_buffer(4096)
            self._send(box, 0x0148, i, value)
            options.append(value.value)
        selected = self._send(box, 0x0147)  # CB_GETCURSEL
        index = _format_index(options, selected, suffix)
        if index is None:
            return None
        if selected != index:
            self.check()
            if not self.g.IsWindowEnabled(box) or self._send(box, 0x014E, index) != index:
                raise ValueError("Cannot switch the output file type")
            # A native programmatic selection doesn't emit CBN_SELCHANGE.
            self._send(self.g.GetParent(box), 0x0111, 0x10000 | 0x470, ctypes.c_void_p(box))
            self._guard()
            if self._send(box, 0x0147) != index:
                raise RuntimeError("Output format changed. Verify the dialog.")
        return box, index

    def set_name(self, name):
        self.check()
        if self._type_host() is not None:
            # WM_SETTEXT may change the visible edit without changing the
            # filename held by the shell. Give the actual edit focus and send
            # literal input so that the dialog commits the new selection.
            from .backends.win_text import send_literal

            edit = self.auto.ControlFromHandle(self.edit)
            if edit is None:
                raise RuntimeError("No filename edit")
            edit.SetFocus()

            def guard():
                self._guard()
                if not edit.HasKeyboardFocus:
                    raise RuntimeError("Filename focus changed. No save.")

            guard()
            # A file type change can post a second focus transfer to the shell.
            # Check the live edit on both sides of a short settling interval.
            time.sleep(0.16)
            guard()
            self.check()
            self._send(self.edit, 0x00B1, 0, ctypes.c_void_p(-1))  # EM_SETSEL
            send_literal(self.auto, name, guard)
        elif not self._send(self.edit, self.c.WM_SETTEXT, 0, ctypes.c_wchar_p(name)):
            raise RuntimeError("Filename edit rejected the path")

    def verify_name(self, name):
        self.check(ready=True)
        if self._text(self.edit, len(name.encode("utf-16-le")) // 2 + 2) != name:
            raise _PendingInput(
                "Filename readback mismatch. No save requested. Inspect focus and format before continuing."
            )

    def invoke(self):
        self._guard()
        self._send(self.button, self.c.BM_CLICK)

    def closed(self):
        return not self.g.IsWindow(self.hwnd) or not self.g.IsWindowVisible(self.hwnd)


def open_save_dialog(agent, interaction, title, path):
    """Use the standard shortcut only on the exact existing document requested."""
    import win32con
    import win32gui

    from .app_switch import _describe, activate, find_window

    _require_new(_destination(path))
    agent._wait(0)
    source = _describe(find_window(title))
    b = agent.backend
    b.check_access("control", source.hwnd)

    def owned_popup(hwnd):
        return (
            hwnd
            and win32gui.GetClassName(hwnd) == "#32770"
            and (
                hwnd == source.hwnd
                or win32gui.GetAncestor(hwnd, win32con.GA_ROOTOWNER) == source.hwnd
            )
            and _describe(hwnd).pid == source.pid
        )

    def guard():
        agent._wait(0)
        b.check_foreground()
        if b.binding != (source.hwnd, source.pid) or _describe(source.hwnd) != source:
            raise RuntimeError("Document changed")

    popup = win32gui.GetForegroundWindow()
    if not owned_popup(popup):
        if source.cls == "#32770" or not win32gui.IsWindowEnabled(source.hwnd):
            raise RuntimeError("Inspect the application's open modal dialog first.")
        if not activate(title).startswith("Active window:") or _describe(source.hwnd) != source:
            raise RuntimeError(
                "Could not focus the requested document. Check for an open Save As dialog."
            )
        b.bind_current(source.title)
        guard()
        interaction.active = True
        try:
            interaction.mouse.run("key", keys=["ctrl", "shift", "s"], guard=guard, wait=agent._wait)
        finally:
            interaction.active = False
        popup = None
    deadline = time.monotonic() + 3.0
    while time.monotonic() < deadline:
        agent._wait(0.08)
        h = win32gui.GetForegroundWindow()
        if not popup and (not h or h == source.hwnd):
            continue
        if (popup and h != popup) or not owned_popup(h):
            raise RuntimeError("Unexpected focus after shortcut. Inspect before continuing.")
        popup = h
        caption = win32gui.GetWindowText(h)
        if (
            not caption.strip()
            or not win32gui.IsWindowVisible(h)
            or not win32gui.IsWindowEnabled(h)
        ):
            continue
        if _caption(caption) not in _CAPTIONS:
            raise RuntimeError("Unexpected modal dialog. No save requested.")
        agent._wait(0.22)
        if win32gui.GetForegroundWindow() != popup or not owned_popup(popup):
            raise RuntimeError("Save As dialog changed before it was ready.")
        b.bind_current(caption)
        if b.binding != (popup, source.pid):
            raise RuntimeError("Save As dialog changed during binding.")
        return popup
    raise RuntimeError(
        "Shortcut sent. No standard Save As dialog detected. Check the active window and file state before choosing another route."
    )


def save_as(agent, path: str) -> str:
    """Fill one absolute filename and wait for a stable file after a single save."""
    agent._wait(0)
    dest = _destination(path)
    _require_new(dest)
    dialog = _SaveDialog(agent.backend)
    choice = dialog.choose_format(dest.suffix)
    if choice:
        agent._wait(0.15)
    agent._wait(0)
    dialog.set_name(str(dest))
    # UIA/SendInput returns when events are queued. Let the shell consume
    # those events without redispatching input or accepting another window.
    ready_by = time.monotonic() + 1.6
    while True:
        agent._wait(0.08)
        try:
            dialog.verify_name(str(dest))
            break
        except _PendingInput:
            if time.monotonic() >= ready_by:
                raise
    if choice:
        host, expected = choice
        actual = (
            dialog._send(host, 0x0147) if isinstance(host, int) else dialog._selected_format(host)
        )
        if actual != expected:
            raise RuntimeError("Format changed while typing the name. No save.")
    agent._wait(0)
    # Recheck after native reads and permission dialogs, which can block.
    _require_new(dest)
    dialog.verify_name(str(dest))
    agent._wait(0)
    _require_new(dest)
    try:
        dialog.invoke()
    except TimeoutError:
        # The command may already be running. Only check the destination,
        # never issue another click or accept a confirmation dialog.
        pass
    deadline = time.monotonic() + 8
    previous = None
    stable_since = 0.0
    invalid_image = None
    reason = "the exact file was not confirmed after the dialog closed"
    while time.monotonic() < deadline:
        try:
            agent._wait(0.12)
        except InterruptedError:
            return "UNVERIFIED: stopped after the Save command. Inspect before any retry."
        if not dialog.closed():
            if not dialog.g.IsWindowEnabled(dialog.hwnd):
                return "UNVERIFIED: pending confirmation. Do not accept an overwrite or retry."
            continue
        try:
            _check_folder(dest)
            info = dest.lstat()
        except FileNotFoundError:
            previous = None
            continue
        except (OSError, ValueError):
            break
        if (
            not stat.S_ISREG(info.st_mode)
            or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
        ):
            break
        if info.st_size == 0:
            previous = None
            reason = "the file is empty"
            continue
        now = _stamp(info)
        if now != previous:
            previous = now
            stable_since = time.monotonic()
            reason = "the file is still changing"
            continue
        if now == invalid_image or time.monotonic() - stable_since < 0.48:
            continue
        try:
            # A writer can pause while still owning the destination. Hold a
            # read-only sharing lock throughout the final check on Windows.
            with _deny_writers(dest):
                if _stamp(dest.lstat()) != now:
                    previous = None
                    continue
                try:
                    verify_image_file(dest)
                except (ValueError, OSError):
                    # Skip repeated decoding of the same incomplete bytes, but
                    # allow the original writer to finish within the deadline.
                    invalid_image = now
                    reason = "image format mismatch, damaged image or verification limit exceeded"
                    continue
                if _stamp(dest.lstat()) != now:
                    previous = None
                    continue
                agent._wait(0)
                if time.monotonic() < deadline:
                    return f"executed: saved {dest} ({info.st_size} bytes)"
        except InterruptedError:
            return "UNVERIFIED: stopped after the Save command. Inspect before any retry."
        except OSError:
            reason = "the file is still open for writing or unavailable"
    return f"UNVERIFIED: Save requested once, {reason}. Inspect before any retry."


def _stamp(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


def _deny_writers(path):
    """The returned handle is a context manager closed after verification."""
    if os.name == "nt":
        from contextlib import ExitStack

        import win32file

        try:
            handle = win32file.CreateFile(
                str(path),
                win32file.GENERIC_READ,
                win32file.FILE_SHARE_READ,
                None,
                win32file.OPEN_EXISTING,
                win32file.FILE_FLAG_OPEN_REPARSE_POINT,
                None,
            )
        except win32file.error as exc:
            raise OSError("Cannot acquire a read-only sharing handle") from exc
        cleanup = ExitStack()
        cleanup.callback(handle.Close)
        return cleanup
    return path.open("rb")


_IMAGE_TYPES = {
    ".png": "PNG",
    ".apng": "PNG",
    ".jpg": "JPEG",
    ".jpeg": "JPEG",
    ".jfif": "JPEG",
    ".gif": "GIF",
    ".bmp": "BMP",
    ".webp": "WEBP",
    ".tif": "TIFF",
    ".tiff": "TIFF",
    ".ico": "ICO",
}
_MAX_IMAGE_BYTES = 64 * 1024 * 1024
_MAX_IMAGE_PIXELS = 40_000_000
_MAX_FRAMES = 128


def verify_image_file(path: str | Path) -> None:
    """Require a complete, matching, decodable image. Ignore non-image extensions."""
    from io import BytesIO

    from PIL import Image

    path = Path(path)
    fmt = _IMAGE_TYPES.get(path.suffix.casefold())
    if fmt is None:
        return
    if not path.is_absolute():
        raise ValueError("An absolute local image path is required")
    if os.name == "nt":
        path = _destination(str(path))
    _check_folder(path)
    info = path.lstat()
    if (
        not stat.S_ISREG(info.st_mode)
        or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
        or not 0 < info.st_size <= _MAX_IMAGE_BYTES
    ):
        raise ValueError("Not a nonempty regular image within the byte limit")
    with path.open("rb") as handle:
        data = handle.read(info.st_size + 1)
    if len(data) != info.st_size:
        raise OSError("Image changed while reading")
    # Some Pillow decoders tolerate a missing trailer (including PNG IEND CRC).
    trailers = {"PNG": b"\x00\x00\x00\x00IEND\xaeB\x60\x82", "JPEG": b"\xff\xd9", "GIF": b";"}
    if fmt in trailers and not data.endswith(trailers[fmt]):
        raise ValueError(f"Incomplete {fmt} trailer")
    if fmt == "WEBP" and int.from_bytes(data[4:8], "little") + 8 != len(data):
        raise ValueError("Incomplete WEBP container")
    if fmt == "BMP" and int.from_bytes(data[2:6], "little") != len(data):
        raise ValueError("Incomplete BMP container")
    if fmt == "ICO":
        count = int.from_bytes(data[4:6], "little")
        if not 1 <= count <= _MAX_FRAMES or len(data) < 6 + count * 16:
            raise ValueError("Invalid icon directory")
        for i in range(6, 6 + count * 16, 16):
            size = int.from_bytes(data[i + 8 : i + 12], "little")
            offset = int.from_bytes(data[i + 12 : i + 16], "little")
            if not size or offset + size > len(data):
                raise ValueError("Incomplete icon data")
    try:
        with Image.open(BytesIO(data), formats=[fmt]) as image:
            if image.format != fmt or image.width * image.height > _MAX_IMAGE_PIXELS:
                raise ValueError("Image format or dimensions are unsupported")
            image.verify()
        with Image.open(BytesIO(data), formats=[fmt]) as image:
            pixels = 0
            for index in range(_MAX_FRAMES + 1):
                if index:
                    try:
                        image.seek(index)
                    except EOFError:
                        break
                pixels += image.width * image.height
                if index >= _MAX_FRAMES or pixels > _MAX_IMAGE_PIXELS:
                    raise ValueError("Image exceeds the frame or pixel budget")
                image.load()
    except (ValueError, OSError):
        raise
    except Exception as exc:  # Normalize differing image decoder exceptions.
        raise ValueError(f"Invalid {fmt} image") from exc
    if _stamp(path.lstat()) != _stamp(info):
        raise OSError("Image changed during verification")
