"""Background control contract tested with isolated, in-memory UIA objects."""

import sys
from types import SimpleNamespace

import pytest

if sys.platform != "win32":
    pytest.skip("Windows only", allow_module_level=True)

from src import background as bg


class Node:
    def __init__(self, name, aid, *, edit=False, pattern=True):
        self.Name = name
        self.ProcessId = 10
        self.NativeWindowHandle = 0
        self.IsEnabled = True
        self.IsOffscreen = False
        self.IsPassword = False
        self.IsReadOnly = False
        self.ControlTypeName = "EditControl" if edit else "ButtonControl"
        self.AutomationId = aid
        self.parent = None
        self.children = []
        self.pattern = pattern
        self.Value = "draft"
        self.actions = []
        self.runtime = [100, id(self)]

    def attach(self, *children):
        for ch in children:
            ch.parent = self
            self.children.append(ch)

    def GetRuntimeId(self):
        return self.runtime

    def GetParentControl(self):
        return self.parent

    def GetFirstChildControl(self):
        return self.children[0] if self.children else None

    def GetNextSiblingControl(self):
        siblings = self.parent.children
        i = siblings.index(self) + 1
        return siblings[i] if i < len(siblings) else None

    def GetPattern(self, kind):
        assert not self.IsPassword
        if not self.pattern:
            return None
        if kind == ("value" if self.ControlTypeName == "EditControl" else "press"):
            return self

    def Invoke(self, waitTime):
        self.actions.append("invoked")
        return True

    def SetValue(self, text, waitTime):
        self.Value = text
        self.actions.append("filled")
        return True

    def SetFocus(self):
        pytest.fail("must not transfer focus")

    def Click(self):
        pytest.fail("must not inject mouse input")


@pytest.fixture
def scene(monkeypatch):
    root = Node("Editor", "root")
    root.NativeWindowHandle = 13
    field = Node("Title", "identifier", edit=True)
    button = Node("Next", "continue")
    root.attach(field, button)
    info = SimpleNamespace(pid=10)
    monkeypatch.setattr(bg, "_describe", lambda h: info)
    calls = []
    backend = SimpleNamespace(
        _auto=SimpleNamespace(
            ControlFromHandle=lambda h: root,
            PatternId=SimpleNamespace(InvokePattern="press", ValuePattern="value"),
        ),
        check_access=lambda op, h: calls.append((op, h)),
    )

    def run(query="", action="read", text="", guard=None):
        return bg.background_controls(
            backend, 13, query=query, action=action, text=text, guard=guard
        )

    return SimpleNamespace(
        root=root, field=field, button=button, backend=backend, calls=calls, run=run
    )


def test_read_filters_and_omits_values_unless_queried(scene):
    labels = scene.run()
    assert "Title" in labels and "Next" in labels and "draft" not in labels
    filtered = scene.run("tit")
    assert "#identifier" in filtered and "draft" in filtered and "Next" not in filtered
    assert scene.calls == [("read", 13)] * 2


def test_native_invoke_requires_exact_name_and_both_grants(scene):
    assert scene.run("Nex", "invoke").startswith("NOT EXECUTED")
    assert not scene.button.actions
    assert scene.run("next", "invoke").startswith("executed:")
    assert scene.calls == [("read", 13), ("read", 13), ("control", 13)]
    assert scene.button.actions == ["invoked"]


def test_same_named_controls_can_be_selected_by_automation_id(scene):
    another = Node("Next", "another")
    scene.root.attach(another)
    assert "multiple" in scene.run("Next", "invoke")
    assert scene.run("#another", "invoke").startswith("executed:")
    assert another.actions == ["invoked"] and not scene.button.actions


def test_named_field_is_set_and_verified_without_echo(scene):
    result = scene.run("#identifier", "set_value", "中文 ✓ 123")
    assert "verified" in result and "中文" not in result
    assert scene.field.Value == "中文 ✓ 123"
    assert scene.field.actions == ["filled"]


@pytest.mark.parametrize(
    "field,value",
    [("IsPassword", True), ("IsEnabled", False), ("IsOffscreen", True), ("ProcessId", 11)],
)
def test_protected_or_wrong_process_subtree_cannot_be_accessed(scene, field, value):
    setattr(scene.field, field, value)
    scene.field.attach(Node("Private child", "sub"))
    result = scene.run()
    assert "Title" not in result and "Private child" not in result
    assert "NOT EXECUTED" in scene.run("Title", "set_value", "hello")
    assert not scene.field.actions


@pytest.mark.parametrize("attr,value", [("IsReadOnly", True), ("pattern", False)])
def test_no_input_fallback(scene, attr, value):
    setattr(scene.field, attr, value)
    assert scene.run("Title", "set_value", "hello").startswith("NOT EXECUTED")
    assert not scene.field.actions


def test_safety_never_forced(scene):
    scene.button.Name = "发送"
    assert "BLOCKED" in scene.run("#continue", "invoke")
    assert "BLOCKED" in scene.run("Title", "set_value", "secret")
    assert not scene.button.actions and not scene.field.actions


@pytest.mark.parametrize(
    "field,value",
    [
        ("parent", None),
        ("Name", "Changed"),
        ("runtime", []),
        ("IsEnabled", False),
        ("ProcessId", 99),
        ("IsPassword", True),
    ],
)
def test_recheck_after_permission_prompt(scene, field, value):
    def access(op, hwnd):
        if op == "control":
            setattr(scene.button, field, value)

    scene.backend.check_access = access
    assert scene.run("Next", "invoke").startswith("NOT EXECUTED")
    assert not scene.button.actions


def test_access_denial_never_invokes(scene):
    def deny(op, hwnd):
        if op == "control":
            raise PermissionError

    scene.backend.check_access = deny
    with pytest.raises(PermissionError):
        scene.run("Next", "invoke")
    assert not scene.button.actions


def test_stop_before_native_commit(scene):
    def stop():
        raise InterruptedError

    with pytest.raises(InterruptedError):
        scene.run("Next", "invoke", guard=stop)
    assert not scene.button.actions


def test_bounded_scan_cannot_claim_unique_match(scene, monkeypatch):
    scene.root.attach(Node("Other", "other"))
    monkeypatch.setattr(bg, "_NODE_LIMIT", 2)
    assert "incomplete" in scene.run("Next", "invoke")
    assert not scene.button.actions


def test_unconfirmed_result_is_not_retried(scene):
    def lost(waitTime):
        scene.button.actions.append("uncertain")
        raise OSError

    scene.button.Invoke = lost
    assert scene.run("Next", "invoke").startswith("UNVERIFIED")
    assert scene.button.actions == ["uncertain"]


def test_declined_close_blocks_background_invoke_without_hiding_controls(scene):
    def declined(hwnd, name, automation_id):
        assert (hwnd, name, automation_id) == (13, "Close", "close-window")
        raise PermissionError("Window close already blocked")

    scene.button.Name = "Close"
    scene.button.AutomationId = "close-window"
    scene.backend.check_invoke = declined
    assert "Close" in scene.run()
    assert scene.run("#close-window", "invoke").startswith("BLOCKED:")
    assert not scene.button.actions
