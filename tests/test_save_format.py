import pytest

from src.save_dialog import _format_index


def test_exact_extension_should_override_last_used_file_type():
    types = ["HEIC (*.heic)", "PNG (*.PNG)", "JPEG (*.jpg;*.jpeg)"]
    assert _format_index(types, 0, ".png") == 1
    assert _format_index(types, 0, ".jpeg") == 2
    assert _format_index(types, 1, ".png") == 1
    with pytest.raises(ValueError, match="No matching"):
        _format_index(types, 0, ".pdf")


def test_never_assume_two_distinct_encodings_are_equivalent():
    types = ["Format 1 (*.txt)", "Format 2 (*.txt)", "All files (*.*)"]
    with pytest.raises(ValueError, match="Multiple"):
        _format_index(types, 2, ".txt")
    assert _format_index(types, 1, ".txt") == 1
    assert _format_index(types, 2, ".bin") is None


@pytest.mark.parametrize("changed", [True, False])
def test_modern_file_type_host_reads_back_an_exact_format(changed):
    from types import SimpleNamespace as NS
    from unittest.mock import Mock

    from src.save_dialog import _SaveDialog

    d = _SaveDialog.__new__(_SaveDialog)
    d.owner = (1, 2)
    d._guard = Mock()
    d.check = Mock()
    d.hwnd = 123
    names = ["Project (*.project)", "PNG (*.png)"]
    value = NS(Value=names[0])
    expand = Mock(ExpandCollapseState=1)
    host = NS(
        ControlTypeName="ComboBoxControl",
        AutomationId="FileTypeControlHost",
        IsOffscreen=False,
        IsEnabled=True,
        ProcessId=2,
        GetPattern=lambda i: {1: value, 2: expand}[i],
    )

    def item(name):
        def select(**kwargs):
            if changed:
                value.Value = name

        return NS(
            Name=name,
            ProcessId=2,
            ControlTypeName="ListItemControl",
            GetPattern=lambda i: NS(Select=select),
        )

    def walk(control, **_):
        return ((c, 1) for c in ([host] if control == 123 else [item(n) for n in names]))

    d.auto = NS(
        ControlFromHandle=lambda hwnd: hwnd,
        WalkControl=walk,
        PatternId=NS(ValuePattern=1, ExpandCollapsePattern=2, SelectionItemPattern=3),
    )
    if changed:
        assert d.choose_format(".png") == (host, names[1])
        assert d.choose_format(".png") == (host, names[1])
    else:
        with pytest.raises(RuntimeError, match="selection not confirmed"):
            d.choose_format(".png")
    expand.Expand.assert_called_once()
    expand.Collapse.assert_called_once()


def test_do_not_open_dialog_for_an_existing_file(monkeypatch, tmp_path):
    import sys
    from types import SimpleNamespace

    from src import save_dialog as sd

    if sys.platform != "win32":
        pytest.skip("Windows only")
    p = tmp_path / "existing.txt"
    p.write_text("protected", encoding="utf8")
    monkeypatch.setattr(sd, "_destination", lambda _: p)
    with pytest.raises(FileExistsError):
        sd.open_save_dialog(SimpleNamespace(), None, "Document", str(p))
    assert p.read_text(encoding="utf8") == "protected"


def test_modern_name_is_typed_into_verified_edit_not_silently_replaced(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import Mock

    from src import save_dialog as sd
    from src.backends import win_text

    d = sd._SaveDialog.__new__(sd._SaveDialog)
    control = SimpleNamespace(SetFocus=Mock(), HasKeyboardFocus=True)
    d.edit = 103
    d.auto = SimpleNamespace(ControlFromHandle=lambda hwnd: control)
    d._guard = Mock()
    d._send = Mock()
    d._type_host = lambda: object()
    d.check = Mock()
    seen = []

    def send(auto, name, guard):
        guard()
        seen.append(name)

    monkeypatch.setattr(win_text, "send_literal", send)
    d.set_name("test 图 1.png")
    assert seen == ["test 图 1.png"] and d._send.call_args.args[1] == 0xB1
    control.HasKeyboardFocus = False
    with pytest.raises(RuntimeError, match="focus"):
        d.set_name("other.png")
    assert len(seen) == 1


def test_post_format_focus_transfer_cannot_type_into_combo(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import Mock

    from src import save_dialog as sd
    from src.backends import win_text

    dialog = sd._SaveDialog.__new__(sd._SaveDialog)
    edit = SimpleNamespace(SetFocus=Mock(), HasKeyboardFocus=True)
    dialog.edit = 103
    dialog.auto = SimpleNamespace(ControlFromHandle=lambda hwnd: edit)
    dialog._type_host = lambda: object()
    dialog._guard = Mock()
    dialog.check = Mock()
    dialog._send = Mock()
    monkeypatch.setattr(
        sd, "time", SimpleNamespace(sleep=lambda delay: setattr(edit, "HasKeyboardFocus", False))
    )
    monkeypatch.setattr(win_text, "send_literal", Mock())
    with pytest.raises(RuntimeError, match="focus"):
        dialog.set_name("report.png")
    dialog._send.assert_not_called()
    win_text.send_literal.assert_not_called()
