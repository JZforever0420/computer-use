"""No desktop input and no changes to any real Claude profile."""
import asyncio
import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from PIL import Image

from test_macos_backend import mac, running_editor  # noqa: F401

from scripts import setup_claude
from src import macos_tools, mcp_server, skill
from src.agent import Agent
from src.config import Config
from src.models import Action, Observation
from src.safety import RiskLevel, SafetyPolicy


def test_profile_and_personal_skill(tmp_path, monkeypatch):
    monkeypatch.setattr(setup_claude, "sys", SimpleNamespace(platform="darwin"))
    monkeypatch.setattr(setup_claude.Path, "home", lambda: tmp_path)
    path = setup_claude.default_config()
    assert path == tmp_path / "Library/Application Support/Claude-3p/claude_desktop_config.json"
    destination = setup_claude.skill_target()
    source = skill.SKILL_PATH.parent / "macos.md"
    setup_claude.install_skill(destination, source, check_only=True)
    assert not destination.exists()
    setup_claude.install_skill(destination, source)
    setup_claude.install_skill(destination, source)
    assert destination.read_bytes() == source.read_bytes()
    body = destination.read_text(encoding="utf8")
    assert "name: computer-use" in body and "mcp__computer__" in body
    assert all(k in body for k in ("observe", "act", "request_access", "vision", "switch_app"))
    assert "不要按字符拆分工具调用" in body
    assert not any(k in body for k in ("gesture", "submit_once", "drag_file"))
    destination.write_text("other")
    with pytest.raises(ValueError, match="different"):
        setup_claude.install_skill(destination, source)
    assert destination.read_text() == "other"


@pytest.mark.parametrize("keys", [
    ["cmd", "q"], ["option", "command", "esc"], ["⌘", "delete"], ["meta", "backspace"],
    ["command", "shiftleft", "q"], ["command", "optionright", "shift", "delete"],
    ["cmd", "ctrlright", "q"], ["⌘", "⇧", "⌥", "backspace"],
])
def test_destructive_mac_shortcuts_require_approval(keys):
    assert SafetyPolicy().assess(Action(kind="key", keys=keys)).level == RiskLevel.HIGH
    assert SafetyPolicy().assess(Action(kind="key", keys=["cmd", "a"])).level == RiskLevel.SAFE


def test_no_cached_listener_on_denied_start(monkeypatch):
    monkeypatch.setattr(mcp_server, "sys", SimpleNamespace(platform="darwin"))
    monkeypatch.setattr(mcp_server, "_hotkey", None)
    listener = Mock()
    listener.start.side_effect = RuntimeError("Input Monitoring")
    monkeypatch.setattr(mcp_server, "HotkeyStop", Mock(return_value=listener))
    for _ in range(2):
        with pytest.raises(RuntimeError):
            mcp_server._ensure_listener()
        assert mcp_server._hotkey is None
    assert listener.start.call_count == 2


def test_wait_smoke_needs_no_permissions_or_global_monitor(monkeypatch, tmp_path):
    agent = Agent(backend=object(), output_dir=tmp_path)
    monkeypatch.setattr(mcp_server, "sys", SimpleNamespace(platform="darwin"))
    monkeypatch.setattr(mcp_server, "_get_agent", lambda: agent)
    monkeypatch.setattr(mcp_server, "_arm", Mock(side_effect=AssertionError))
    assert mcp_server.act(kind="wait", seconds=0) == "executed: wait"
    assert json.loads((tmp_path / "audit.jsonl").read_text())["ok"] is True


def test_mac_vision_reuses_checked_frame_and_limits_scope():
    server = FastMCP("test")
    config = Config()
    backend = Mock(spec=["frame_identity", "capture", "window_matches"])
    backend.frame_identity.return_value = 4
    backend.window_matches.return_value = True

    def capture(region):
        x, y, w, h = region or (-400, 20, 400, 200)
        return Image.new("RGB", (w, h), "white"), (x, y)

    backend.capture.side_effect = capture
    agent = Agent(backend=backend)
    frames = macos_tools.register(server, lambda: agent, Mock(), config)

    def call(**params):
        return asyncio.run(server.call_tool("vision", params))

    result = call(window="Demo", max_side=200)
    assert frames.last_id and result[1].mimeType == "image/png"
    assert "200x100" in result[0].text
    call(frame=frames.last_id, region=[50, 30, 80, 40])
    backend.capture.assert_called_with((-300, 80, 160, 80))
    backend.window_matches.return_value = False
    mismatch = call(window="Other")
    assert "Window mismatch" in mismatch[0].text and "REPLAN" in mismatch[0].text
    assert not frames.last_id
    config.agent.vision = False
    with pytest.raises(ToolError, match="Image capture disabled"):
        call()
    assert backend.capture.call_count == 2


def test_mac_cannot_silently_ignore_windows_app_policy(monkeypatch):
    config = Config()
    config.safety.apps["example.exe"] = "deny"
    monkeypatch.setattr(mcp_server, "sys", SimpleNamespace(platform="darwin"))
    monkeypatch.setattr(mcp_server, "_config", config)
    monkeypatch.setattr(mcp_server, "_agent", None)
    with pytest.raises(RuntimeError, match="policies"):
        mcp_server._get_agent()



def test_app_upgrade_only_replaces_this_checkouts_python(tmp_path):
    profile = tmp_path / "desktop.json"
    old = {"command": "our python", "args": ["our entry.py"]}
    other = {"command": "unrelated"}
    bundle = {"command": "Computer Use for Claude", "args": []}
    profile.write_text(json.dumps({"mcpServers": {"computer": old, "db": other}}))
    backup = setup_claude.register(profile, bundle, previous=old)
    assert json.loads(backup.read_bytes())["mcpServers"]["computer"] == old
    assert json.loads(profile.read_bytes())["mcpServers"] == {"computer": bundle, "db": other}
    assert setup_claude.register(profile, bundle, previous=old) is None
    profile.write_text(json.dumps({"mcpServers": {"computer": other}}))
    with pytest.raises(ValueError, match="unrelated"):
        setup_claude.register(profile, bundle, previous=old)
    assert json.loads(profile.read_bytes())["mcpServers"]["computer"] == other


@pytest.mark.parametrize("permission", ["accessibility", "screen_recording", "input_monitoring"])
def test_access_only_prompts_for_one_explicit_missing_permission(monkeypatch, permission):
    server = FastMCP("test")
    status = dict(accessibility=False, screen_recording=False, input_monitoring=False)
    monkeypatch.setattr(macos_tools, "permissions", lambda _: status.copy())
    prompt = Mock(side_effect=lambda name: status.update({name: True}))
    monkeypatch.setattr(macos_tools, "_prompt", prompt)
    reset = Mock()
    frames = macos_tools.register(server, lambda: SimpleNamespace(backend=object()), reset, Config())
    frames.clear = Mock()

    def call(**args):
        return asyncio.run(server.call_tool("request_access", args))

    call()
    with pytest.raises(ToolError):
        call(prompt="all")
    prompt.assert_not_called()
    reset.assert_not_called()
    frames.clear.assert_not_called()
    result = call(prompt=permission)
    assert result[1][permission] is True
    assert sum(result[1].values()) == 1
    call(prompt=permission)
    prompt.assert_called_once_with(permission)
    reset.assert_called_once_with()
    frames.clear.assert_called_once_with()


def test_mac_switch_expires_frames_and_observations_even_when_target_absent(tmp_path):
    from src.execution import TargetUnavailable

    backend = Mock(spec=["begin_switch", "switch_app"])
    agent = Agent(backend=backend, output_dir=tmp_path)
    server = FastMCP("test")
    reset, arm, disarm = Mock(), Mock(), Mock()
    frames = macos_tools.register(server, lambda: agent, reset, Config(), arm=arm, disarm=disarm)
    frames.clear = Mock()
    agent.pointer_guard.clear = Mock()
    agent.view.previous = object()
    agent.view._before = object()
    backend.switch_app.side_effect = TargetUnavailable("No match")
    query = {"bundle_id": "com.apple.TextEdit", "title": "Untitled"}
    result = asyncio.run(server.call_tool("switch_app", query))
    assert "NOT READY" in result[1]["result"]
    assert agent.view.previous is None and agent.view._before is None
    backend.switch_app.assert_called_once_with("com.apple.TextEdit", "Untitled")
    arm.assert_called_once_with(agent)
    disarm.assert_called_once_with(agent)
    agent.pointer_guard.clear.assert_called_once()
    reset.assert_called_once()
    frames.clear.assert_called_once()
    agent.stop_event.set()
    result = asyncio.run(server.call_tool("switch_app", query))
    assert result[1]["result"].startswith("STOPPED")
    assert backend.switch_app.call_count == 1
    agent.stop_event.clear()
    arm.side_effect = RuntimeError("Input monitoring unavailable")
    with pytest.raises(ToolError, match="Input monitoring"):
        asyncio.run(server.call_tool("switch_app", query))
    assert backend.begin_switch.call_count == 2
    assert disarm.call_count == 2
    assert backend.switch_app.call_count == 1


def test_mac_skill_upgrades_only_known_unmodified_file(tmp_path, monkeypatch):
    import hashlib

    source = tmp_path / "macos.md"
    source.write_text("new")
    path = tmp_path / "SKILL.md"
    path.write_text("previous")
    monkeypatch.setattr(setup_claude, "sys", SimpleNamespace(platform="darwin"))
    monkeypatch.setattr(setup_claude, "_PREVIOUS_MAC_SKILL",
                        hashlib.sha256(path.read_bytes()).hexdigest())
    setup_claude.install_skill(path, source, check_only=True)
    assert path.read_text() == "previous"
    setup_claude.install_skill(path, source)
    assert path.read_text() == "new"
    path.write_text("custom")
    with pytest.raises(ValueError, match="different"):
        setup_claude.install_skill(path, source)
    assert path.read_text() == "custom"


def test_mac_type_uses_one_field_and_expires_its_ref(tmp_path, monkeypatch):
    from src.models import Element, Observation

    backend = Mock(spec=["type_text", "check_foreground"])
    backend.type_text.return_value = "verified by field readback (AX, 5 input steps)"
    agent = Agent(backend=backend, output_dir=tmp_path)
    field = Element(id="e2", role="AXTextArea", focused=True, actions=["set_value"])
    monkeypatch.setattr(mcp_server, "_snapshot", Observation(elements=[field]))
    monkeypatch.setattr(mcp_server, "_get_agent", lambda: agent)
    monkeypatch.setattr(mcp_server, "_arm", Mock())
    monkeypatch.setattr(mcp_server, "_armed_until", 0)
    monkeypatch.setattr(mcp_server, "sys", SimpleNamespace(platform="darwin"))
    text = "中，A 🙂"
    result = mcp_server.act(kind="type", target="e2", text=text)
    assert "verified by field readback" in result and "Refs expired" in result
    assert "Stale" in mcp_server.act(kind="type", target="e2", text=text)
    backend.type_text.assert_called_once_with(text, element_id="e2")
    assert text not in (tmp_path / "audit.jsonl").read_text()


def test_mac_tool_launch_is_explicit_and_does_not_accept_a_string(tmp_path):
    server = FastMCP("test")
    backend = Mock(spec=["begin_switch", "switch_app"])
    backend.switch_app.return_value = "Launched."
    agent = Agent(backend=backend, output_dir=tmp_path)
    macos_tools.register(server, lambda: agent, Mock(), Config())
    params = {"bundle_id": "com.apple.TextEdit"}
    with pytest.raises(ToolError):
        asyncio.run(server.call_tool("switch_app", {**params, "launch": "false"}))
    backend.switch_app.assert_not_called()
    result = asyncio.run(server.call_tool("switch_app", {**params, "launch": True}))
    assert result[1]["result"] == "Launched."
    backend.switch_app.assert_called_once_with("com.apple.TextEdit", "", launch=True)


def test_implicit_mac_field_and_legacy_ids_share_current_observation(monkeypatch, tmp_path):
    from src.models import Element, Observation

    backend = Mock(spec=["type_text", "click", "check_foreground"])
    backend.type_text.return_value = "verified by field readback"
    agent = Agent(backend=backend, output_dir=tmp_path)
    field = Element(id="e2", role="AXTextArea", focused=True, actions=["set_value"])
    monkeypatch.setattr(mcp_server, "_snapshot", Observation(elements=[field]))
    monkeypatch.setattr(mcp_server, "_get_agent", lambda: agent)
    monkeypatch.setattr(mcp_server, "_arm", Mock())
    monkeypatch.setattr(mcp_server, "_armed_until", 0)
    monkeypatch.setattr(mcp_server, "sys", SimpleNamespace(platform="darwin"))
    assert "verified" in mcp_server.act(kind="type", text="demo")
    result = mcp_server.act(action_json=Action(kind="type", element_id="e2", text="demo"))
    assert result.startswith("NOT EXECUTED") and "REPLAN" in result
    assert "REPLAN" in mcp_server.act(action_json=Action(kind="click", x=20, y=10))
    backend.type_text.assert_called_once_with("demo", element_id="e2")
    backend.click.assert_not_called()
    agent.stop_event.set()
    assert "STOPPED" in mcp_server.act(kind="type", text="more")


@pytest.fixture
def document(mac, running_editor, monkeypatch, tmp_path):
    """Selected document with working AX focus, no real screen, keyboard or clipboard."""
    agent = Agent(backend=mac, output_dir=tmp_path)
    mac.switch_app("com.apple.TextEdit", "Demo")
    mac._bounds = Mock(return_value=(10, 20, 160, 100))
    mac.capture = Mock(side_effect=lambda region: (
        Image.new("RGB", region[2:], "white"), region[:2]) if region else
        (Image.new("RGB", (160, 100), "white"), (10, 20)))
    mac._as.nodes["field"].update(AXValue="private draft", AXNumberOfCharacters=13,
                                  AXDescription="private label", AXSelectedTextRange=(13, 0))
    mac._as.kAXValueCFRangeType = 4
    mac._as.AXValueGetValue = lambda value, kind, _: (True, value)
    m = FastMCP("test")
    frames = macos_tools.register(m, lambda: agent, mcp_server._reset_snapshot, Config(),
                                   observe_focus=mcp_server._mac_focus)
    for key, value in dict(_get_agent=lambda: agent, _agent=agent, _mac_frames=frames,
                           _snapshot=Observation(), _interaction=None, _arm=Mock(), _armed_until=0,
                           sys=SimpleNamespace(platform="darwin")).items():
        monkeypatch.setattr(mcp_server, key, value)
    return mac, agent, frames, m


def test_same_document_vision_and_key_include_fresh_ax_evidence(document):
    b, _, frames, m = document
    meta = asyncio.run(m.call_tool("vision", {}))[0].text
    first = mcp_server._snapshot.elements[0]
    assert first.id in meta and "private" not in meta and not first.value
    assert "Fresh AX focus" in meta and first.id in b._selections
    previous = frames.last_id
    text, _ = mcp_server.act(kind="key", keys=["a"], next_frame=True, frame=previous)
    b._gui.press.assert_called_once_with("a")
    second = mcp_server._snapshot.elements[0]
    assert first.id != second.id and first.id not in b._elements
    assert second.id in text and "private" not in text and "Fresh AX focus" in text
    assert frames.last_id != previous
    b._as.nodes["field"]["AXSelectedTextRange"] = (0, 1)
    result = mcp_server.act(kind="type", target=second.id, text="example")
    assert "NOT EXECUTED" in result and "selection" in result
    b._as.CGEventPost.assert_not_called()


@pytest.mark.parametrize("change", [
    "protected", "disabled", "foreign", "crop", "lost", "stop", "sheet", "stale", "title",
])
def test_post_key_focus_is_scoped_and_never_retries(document, change):
    b, agent, frames, m = document
    params = {"region": [30, 30, 40, 40]} if change == "crop" else {}
    asyncio.run(m.call_tool("vision", params))
    if change == "crop":
        assert b._observed_focus is None and not mcp_server._snapshot.elements
        assert "NOT EXECUTED" in mcp_server.act(kind="key", keys=["a"])
        b._gui.press.assert_not_called()
        return

    def press(_):
        field = b._as.nodes["field"]
        if change == "protected":
            field["AXProtectedContent"] = True
        if change == "disabled":
            field["AXEnabled"] = False
        if change == "foreign":
            field["AXWindow"] = "other_window"
        if change == "lost":
            b._as.nodes["root"]["AXFocusedApplication"] = "other_app"
        if change == "stop":
            agent.stop_event.set()
        if change == "sheet":
            b._on_sheet = Mock(return_value=True)
        if change == "title":
            b._as.nodes["window"]["AXTitle"] = "New title"

    b._gui.press.side_effect = press
    if change == "stale":
        b._as.nodes["app"]["AXFocusedUIElement"] = "button"
    result = mcp_server.act(kind="key", keys=["a"], next_frame=True, frame=frames.last_id)
    if change == "stale":
        assert result.startswith("NOT EXECUTED")
        b._gui.press.assert_not_called()
        return
    b._gui.press.assert_called_once_with("a")
    text = result[0] if isinstance(result, list) else result
    assert text.startswith("executed: key") and "Fresh AX focus" not in text
    assert b._observed_focus is None and not mcp_server._snapshot.elements
    if change in ("lost", "stop", "foreign", "title"):
        assert "Do not replay" in text and not frames.last_id and isinstance(result, str)


@pytest.mark.parametrize("outcome", ["verified", "unknown", "moved"])
def test_switch_and_verified_input_need_no_repeated_observation(document, outcome):
    b, _, _, m = document
    status = asyncio.run(m.call_tool("switch_app", {"bundle_id": "com.apple.TextEdit"}))
    field = mcp_server._snapshot.elements[0]
    assert field.id in status[1]["result"] and "private" not in status[1]["result"]
    b.capture.assert_not_called()

    def type_once(text, element_id):
        assert field.id == element_id
        if outcome == "moved":
            b._as.nodes["app"]["AXFocusedUIElement"] = "button"
        return "readback unconfirmed" if outcome == "unknown" else "verified by field readback"

    b.type_text = Mock(side_effect=type_once)
    result = mcp_server.act(kind="type", target=field.id, text="new")
    assert not mcp_server._snapshot.elements and field.id not in b._elements
    assert ("Fresh AX focus" in result) == (outcome == "verified")
    key = mcp_server.act(kind="key", keys=["a"])
    assert ("executed: key" in key) == (outcome == "verified")
    assert b._gui.press.call_count == int(outcome == "verified")
    b.type_text.assert_called_once()


@pytest.mark.parametrize("during", ["vision", "post_key", "after_focus"])
def test_discard_focus_and_picture_if_focus_moves_during_capture(document, during):
    b, _, frames, m = document
    if during != "vision":
        asyncio.run(m.call_tool("vision", {}))
    original = b.capture if during != "after_focus" else b.observe_focus

    def change(*args, **kwargs):
        data = original(*args, **kwargs)
        b._as.nodes["app"]["AXFocusedUIElement"] = "button"
        return data

    if during == "after_focus":
        b.observe_focus = change
    else:
        b.capture = change
    if during == "vision":
        result = asyncio.run(m.call_tool("vision", {}))
        assert len(result) == 1 and "REPLAN" in result[0].text
    else:
        result = mcp_server.act(kind="key", keys=["a"], next_frame=True, frame=frames.last_id)
        assert isinstance(result, str) and "executed: key" in result and "Do not replay" in result
        b._gui.press.assert_called_once_with("a")
    assert not frames.last_id and not mcp_server._snapshot.elements and b._observed_focus is None


@pytest.mark.parametrize("change", ["different_field", "late_draft", "unknown_size", "empty"])
def test_switched_field_and_empty_status_are_one_observation(document, change):
    b, _, _, m = document
    field = b._as.nodes["field"]
    field["AXNumberOfCharacters"] = 0
    original = b.observe_focus

    def after_activation(expected, **kwargs):
        assert expected == "field"
        if change == "different_field":
            b._as.nodes["app"]["AXFocusedUIElement"] = "button"
        if change == "late_draft":
            field["AXNumberOfCharacters"] = 13
        if change == "unknown_size":
            del field["AXNumberOfCharacters"]
        return original(expected, **kwargs)

    b.observe_focus = after_activation
    status = asyncio.run(m.call_tool("switch_app", {"bundle_id": "com.apple.TextEdit"}))[1]["result"]
    if change == "different_field":
        assert "empty=" not in status and "Focused field" not in status
        assert not mcp_server._snapshot.elements and b._observed_focus is None
    else:
        ref = mcp_server._snapshot.elements[0].id
        assert ref in status and "private" not in status
        if change == "unknown_size":
            assert "empty=" not in status and ref not in b._field_sizes
        else:
            assert f"empty={change == 'empty'}" in status
            assert b._field_sizes[ref] == (0 if change == "empty" else 13)


@pytest.mark.parametrize("case", ["ok", "stale", "focus", "selection", "unconfirmed", "changed"])
def test_type_with_inline_frame_keeps_original_field_and_readback_checks(document, case):
    b, _, frames, m = document
    asyncio.run(m.call_tool("vision", {}))
    field = mcp_server._snapshot.elements[0]
    frame = frames.last_id
    if case == "stale":
        frames.clear()
    if case == "focus":
        b._as.nodes["app"]["AXFocusedUIElement"] = "button"
    if case == "selection":
        b._as.nodes["field"]["AXSelectedTextRange"] = (0, 2)
    else:
        def send(text, element_id):
            if case == "changed":
                b._as.nodes["app"]["AXFocusedUIElement"] = "button"
            return "readback unconfirmed" if case == "unconfirmed" else "verified by field readback"
        b.type_text = Mock(side_effect=send)
    data = dict(kind="type", frame=frame, target=field.id, text="abc", next_frame=True)
    result = mcp_server.act(**data)
    if case in ("stale", "focus", "selection"):
        assert result.startswith("NOT EXECUTED")
        b._as.CGEventPost.assert_not_called()
        if case != "selection":
            b.type_text.assert_not_called()
        return
    if case == "ok":
        assert result[0].startswith("executed: type") and result[1].data.startswith(b"\x89PNG")
        assert frames.last_id and frames.last_id != frame
    else:
        assert isinstance(result, str) and "REPLAN" in result and not frames.last_id
    assert "NOT EXECUTED" in mcp_server.act(**data)
    b.type_text.assert_called_once_with("abc", element_id=field.id)
