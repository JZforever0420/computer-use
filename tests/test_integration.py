import json
import threading

import pytest

from scripts.setup_claude import register
from src.brain import Brain, parse_action
from src.models import Action, Element
from src.overlay_art import Scene


def test_registration_is_idempotent_and_preserves_other_servers(tmp_path):
    path = tmp_path / "配置.json"
    original = {"mcpServers": {"example": {"command": "old"}}, "other": {"key": "中文"}}
    path.write_text(json.dumps(original), encoding="utf-8-sig")
    entry = {"command": "python.exe", "args": ["test"]}
    backup = register(path, entry)
    assert json.loads(backup.read_bytes()) == original
    patched = json.loads(path.read_bytes())
    assert patched["mcpServers"].pop("computer") == entry and patched == original
    assert register(path, entry) is None


def test_invalid_claude_config_untouched(tmp_path):
    path = tmp_path / "profile.json"
    path.write_text("{", encoding="utf-8")
    with pytest.raises(ValueError):
        register(path, {})
    assert path.read_text() == "{"


def test_negative_screen_and_dpi_pill_centering_expiration_and_no_banner_restart():
    scene = Scene()
    mouse = (100, 100)
    scene.update(("banner", "正在使用电脑"), 0.0, mouse)
    scene.update(("cursor", -510, 100), 0.0, mouse)
    scene.update(("highlight", (-530, 90, 40, 20), ""), 0.0, mouse)
    scene.update(("ripple", -510, 100), 0.18, mouse)
    scene.update(("banner", "正在点击"), 0.26, mouse)
    monitor = (-1920, -180, 0, 900)
    layers = {l.name: l for l in scene.layers(0.32, monitor, 1.5, mouse)}
    assert layers["pill"].opacity == 255
    assert layers["pill"].left + layers["pill"].image.width // 2 == -960
    assert layers["edge0"].top == -180
    assert layers["ring0"].left + layers["ring0"].image.width // 2 == -510
    assert layers["focus0"].left < -530
    scene.update(("dismiss", 0), 0.4, mouse)
    assert list(scene.layers(0.8, monitor, 1.5, mouse)) == []


@pytest.mark.parametrize(
    "root", ["http://example", "http://example/v1/", "http://example/v1/chat/completions"]
)
def test_third_party_urls_and_no_empty_bearer(root):
    b = Brain(base_url=root, model="local", api_key="")
    assert b._url == "http://example/v1/chat/completions"
    assert "Authorization" not in b._headers


def test_reasoning_is_not_an_action():
    action = parse_action('<think>{"kind":"done"}</think> {"kind":"wait"}')
    assert action.kind == "wait"


@pytest.mark.parametrize(
    "fields",
    [
        {"kind": "click"},
        {"kind": "key", "keys": []},
        {"kind": "set_value", "text": "x"},
        {"kind": "wait", "seconds": -2},
    ],
)
def test_invalid_action_fails_before_execution(fields):
    with pytest.raises(ValueError):
        Action(**fields)


def test_direct_mcp_uses_observed_id_once_then_requires_new_snapshot(tmp_path, monkeypatch):
    from src import mcp_server
    from src.agent import Agent
    from src.models import Observation

    class Backend:
        def __init__(self):
            self.calls = []

        def observe(self):
            self.calls.append("observe")
            return Observation(elements=[Element(id="e8", name="Next", role="ButtonControl")])

        def invoke(self, element_id):
            self.calls.append(element_id)

    backend = Backend()
    stop = threading.Event()
    agent = Agent(backend=backend, output_dir=tmp_path, stop_event=stop)
    monkeypatch.setattr(mcp_server, "_agent", agent)
    monkeypatch.setattr(mcp_server, "_arm", lambda a: None)
    monkeypatch.setattr(mcp_server, "_stop_event", stop)
    monkeypatch.setattr(mcp_server, "_snapshot", Observation())
    assert "Next" in mcp_server.observe()
    invoke = Action(kind="invoke_element", element_id="e8")
    assert "executed" in mcp_server.act(invoke)
    assert "stale" in mcp_server.act(invoke.model_dump_json())
    assert backend.calls == ["observe", "e8"]
    stop.set()
    assert "STOPPED" in mcp_server.act(invoke, force=True)


@pytest.mark.parametrize("old_name", ["computer-use", "local_desktop", "computer use"])
def test_migrate_reserved_name_only_for_this_checkout(tmp_path, old_name):
    path = tmp_path / "profile.json"
    entry = {"command": "local", "args": ["script"]}
    path.write_text(json.dumps({"mcpServers": {old_name: entry}}))
    backup = register(path, entry)
    assert backup.is_file()
    assert json.loads(path.read_bytes())["mcpServers"] == {"computer": entry}
    before = path.read_bytes()
    with pytest.raises(ValueError, match="unrelated"):
        register(path, {"command": "other"})
    assert path.read_bytes() == before


def test_migrate_preserves_another_implementation(tmp_path):
    path = tmp_path / "profile.json"
    other = {"command": "other"}
    path.write_text(json.dumps({"mcpServers": {"computer-use": other}}))
    entry = {"command": "ours"}
    register(path, entry)
    servers = json.loads(path.read_bytes())["mcpServers"]
    assert servers == {"computer-use": other, "computer": entry}


def test_model_click_id_routes_through_the_element_policy():
    from src.safety import RiskLevel, SafetyPolicy

    action = parse_action('{"kind":"click","element_id":"e2"}')
    assert action.kind == "invoke_element"
    assert SafetyPolicy().assess(action, element_name="删除").level is RiskLevel.HIGH
    with pytest.raises(ValueError):
        parse_action('{"kind":"click","element_id":"e2","x":2,"y":3}')
