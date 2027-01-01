"""MCP lifetime and controlled movement without user input or windows."""
import asyncio
import threading
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from mcp.server.fastmcp import FastMCP

from src import macos_tools, mcp_server as server
from src.agent import Agent
from src.backends.macos import WindowBindingLost
from src.config import Config
from src.models import Observation
from src.overlay_macos import ACTIVITY_TIMEOUT


@pytest.fixture
def activity(monkeypatch, tmp_path):
    api = FastMCP("session-test")
    backend = Mock(spec=["begin_switch", "switch_app", "reposition", "invalidate_observation"])
    backend.switch_app.return_value = "Active window"
    backend.reposition.return_value = "Repositioned"
    stop = threading.Event()
    agent = Agent(backend=backend, output_dir=tmp_path, overlay=Mock(), stop_event=stop)
    monkeypatch.setattr(server, "_agent", agent)
    monkeypatch.setattr(server, "_stop_event", stop)
    monkeypatch.setattr(server, "_armed_until", 0)
    monkeypatch.setattr(server, "_snapshot", Observation())
    monkeypatch.setattr(server, "sys", SimpleNamespace(platform="darwin"))
    monkeypatch.setattr(server, "_ensure_listener", Mock())
    monkeypatch.setattr(server, "time", SimpleNamespace(monotonic=lambda: 100))
    frames = macos_tools.register(
        api, lambda: agent, server._reset_snapshot, Config(), arm=server._arm_cross,
        disarm=server._mac_idle, reading=server._mac_reading, finish=server._mac_finish,
    )
    frames.clear = Mock()
    agent.pointer_guard.clear = Mock()

    def select(**params):
        return asyncio.run(api.call_tool("switch_app", params))[1]["result"]

    return agent, frames, select, api


def test_mac_activity_stays_visible_across_tools_until_release(activity):
    agent, _, switch, api = activity
    switch(bundle_id="test.app")
    activity = agent.overlay.activity
    assert activity.call_args_list[0].kwargs == {"busy": True}
    activity.assert_called_with("等待模型")
    assert server._armed_until == 100 + ACTIVITY_TIMEOUT
    agent.view.read = Mock(return_value=(Observation(), "observed"))
    server.observe(mode="tree")
    assert activity.call_args_list[-2].args == ("观察",)
    agent.backend.window_matches = Mock(return_value=False)
    asyncio.run(api.call_tool("vision", {"window": "other"}))
    assert activity.call_args_list[-2].args == ("查看画面",)
    agent.perform = Mock(return_value=SimpleNamespace(ok=True, feedback=""))
    server.act(kind="wait", seconds=0)
    activity.assert_called_with("等待模型")
    agent.overlay.dismiss.assert_not_called()
    agent.overlay.finish.assert_not_called()
    switch(bundle_id="")
    agent.overlay.finish.assert_called_once()
    assert server._armed_until == 0
    server._on_stop()
    assert not agent.stop_event.is_set()


def test_mac_stop_during_thinking_does_not_restart_on_return(activity):
    agent, _, switch, _ = activity
    switch(bundle_id="test.app")
    server._on_stop()
    assert agent.stop_event.is_set()
    agent.overlay.dismiss.assert_called_once()
    server._mac_idle(agent)
    agent.overlay.finish.assert_called_once()
    assert server._armed_until == 0
    assert "STOPPED" in switch(bundle_id="test.app", position="center")
    agent.backend.reposition.assert_not_called()


@pytest.mark.parametrize("fail", [True, False])
def test_mac_move_checks_previous_binding_before_reset(activity, fail):
    agent, frames, switch, _ = activity
    agent.view.previous = object()

    def move(direction, *, bundle_id, title):
        assert (direction, bundle_id, title) == ("left", "test.app", "A")
        agent.backend.invalidate_observation.assert_not_called()
        assert server._armed_until == float("inf")
        if fail:
            raise WindowBindingLost("changed")
        return "Repositioned"

    agent.backend.reposition.side_effect = move
    result = switch(bundle_id="test.app", title="A", position="left")
    assert ("REPLAN" if fail else "Repositioned") in result
    agent.backend.begin_switch.assert_not_called()
    agent.backend.switch_app.assert_not_called()
    agent.backend.invalidate_observation.assert_called_once()
    agent.pointer_guard.clear.assert_called_once()
    frames.clear.assert_called_once()
    assert agent.view.previous is None
    agent.overlay.activity.assert_called_with("等待模型")


@pytest.mark.parametrize("params", [
    {"bundle_id": "", "position": "left"}, {"bundle_id": "", "title": "A"},
    {"bundle_id": "test.app", "position": "left", "launch": True},
])
def test_no_implicit_release_or_activation_on_bad_move(activity, params):
    agent, _, switch, _ = activity
    assert "NOT EXECUTED" in switch(**params)
    agent.backend.reposition.assert_not_called()
    agent.backend.switch_app.assert_not_called()
    agent.overlay.finish.assert_not_called()


def test_mac_read_error_cannot_leave_infinite_banner(activity):
    agent, _, _, _ = activity
    with pytest.raises(RuntimeError):
        with server._mac_reading(agent, "观察"):
            assert server._armed_until == float("inf")
            raise RuntimeError
    assert server._armed_until == 100 + ACTIVITY_TIMEOUT
    agent.overlay.activity.assert_called_with("等待模型")


def test_mac_vision_filters_only_own_live_indicator():
    from src.backends.macos import MacOSBackend
    from src.overlay import OVERLAY_TITLE

    def layer(number, pid, title):
        return dict(kCGWindowNumber=number, kCGWindowOwnerPID=pid, kCGWindowName=title)

    items = [
        layer(4, 82, "Floating"), layer(6, 99, OVERLAY_TITLE), layer(1, 99, "Other"),
        layer(5, 80, OVERLAY_TITLE), layer(7, 82, "Document"),
    ]
    assert MacOSBackend._visible_layers(items, 99) == [4, 1, 5, 7]
    assert MacOSBackend._visible_layers(items, 101) == [4, 6, 1, 5, 7]
