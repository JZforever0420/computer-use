"""No desktop input and no changes to any real Claude profile."""
import asyncio
import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from PIL import Image

from scripts import setup_claude
from src import macos_tools, mcp_server, skill
from src.agent import Agent
from src.config import Config
from src.models import Action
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
