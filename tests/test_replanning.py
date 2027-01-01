"""Decision boundaries exercised without foreground UI, model servers or timers."""

import asyncio
import sys
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest
from mcp.server.fastmcp import FastMCP

from examples.skill_smoke import Desktop
from src import mcp_server as server
from src.agent import Agent
from src.brain import Brain, parse_action
from src.cross_app import register
from src.edge import EdgeView
from src.models import Action, Observation, ViewRequest
from src.skill import select
from src.vision_frames import VisionFrames


def call(mcp, tool, **values):
    result = asyncio.run(mcp.call_tool(tool, values))
    return (result[0] if isinstance(result, tuple) else result)[0].text


def harness(name, tmp_path, monkeypatch):
    b = Desktop(name)
    agent = Agent(backend=b, ocr=b, output_dir=tmp_path)
    monkeypatch.setattr(server, "_get_agent", lambda: agent)
    monkeypatch.setattr(server, "_snapshot", Observation())
    monkeypatch.setattr(server, "_arm", Mock())
    monkeypatch.setattr(server, "_armed_until", 0)
    monkeypatch.setattr(server, "_interaction", None)
    return b, agent


@pytest.mark.parametrize(("case", "choice"), [("mixed", "e2"), ("mixed-reverse", "e1")])
def test_both_keeps_two_distinct_channels_and_native_ids(monkeypatch, tmp_path, case, choice):
    b, _ = harness(case, tmp_path, monkeypatch)
    text = call(server.mcp, "observe", mode="both")
    assert "星舟" in text and "长河" in text and "e1" in text and "e2" in text
    assert "(480, 165, 80, 30)" in text and "(480, 305, 80, 30)" in text
    assert b.captures == 1 and b.serial == 2 and server._snapshot.source == "both"
    with pytest.raises(ValueError):
        select(server._snapshot, "click", "预览")
    result = call(server.mcp, "act", kind="click", target=choice)
    assert "星舟预览已打开" in result and b.events == ["星舟/预览"]


def test_native_only_default_and_disabled_ocr_never_read_pixels():
    b = Desktop("mixed")
    view = EdgeView(b, ocr=b)
    assert view.read()[0].source == "tree"
    view.enabled = False
    obs, text = view.read("both")
    assert "OCR disabled" in text and obs.elements and not obs.targets and not b.captures


def test_query_region_and_limit_bound_each_channel():
    b = Desktop("mixed")
    obs, text = EdgeView(b, ocr=b).read("both", limit=1, region=(0, 270, 650, 110))
    assert len(obs.targets) == len(obs.elements) == 1 and not obs.truncated
    assert "e2" in text and "星舟" in text and "长河" not in text
    obs, text = EdgeView(b, ocr=b).read("both", limit=1)
    assert obs.truncated
    with pytest.raises(ValueError, match="truncated"):
        select(obs, "click", "预览")


@pytest.mark.parametrize("when", ["tree", "ocr"])
def test_never_mix_evidence_from_two_windows(tmp_path, monkeypatch, when):
    b, _ = harness("mixed", tmp_path, monkeypatch)
    b.frame_identity = Mock(side_effect=[4, 5] if when == "tree" else [4, 4, 5])
    with pytest.raises(RuntimeError, match="geometry"):
        server.observe(mode="both")
    assert b.captures == (0 if when == "tree" else 1)
    assert server._snapshot == Observation()


def test_hint_does_not_block_an_alternative_path_or_keep_stale_ids(tmp_path, monkeypatch):
    b, _ = harness("nested", tmp_path, monkeypatch)
    first = server.observe()
    assert "Same labels" not in first
    second = server.observe(mode="both")
    assert "Same labels" in second
    assert "Stale" in server.act(kind="click", target="e2")
    assert not b.events
    # A model can explore a different menu before finding the actual command.
    assert server.act(kind="click", target="页面布局").startswith("executed")
    assert b.panel == "页面布局" and not b.events
    assert "Same labels" not in server.observe()
    assert "精简副本" in server.act(kind="click", target="文档工具")
    assert "副本已就绪" in server.act(kind="click", target="精简副本")
    assert b.events == ["精简副本"]


def test_unconfirmed_invoke_returns_to_model_without_replaying(tmp_path, monkeypatch):
    b, _ = harness("receipt", tmp_path, monkeypatch)
    text = server.act(kind="click", target="生成校样")
    assert text.startswith("UNVERIFIED") and "Do not replay" in text
    assert "校样已创建" in server.observe()
    assert b.events == ["生成校样"]


def test_standalone_model_can_request_more_evidence_and_replan(tmp_path):
    b = Desktop("mixed")
    seen = []

    def think(task, screen, history):
        seen.append(screen)
        if len(seen) == 1:
            return Action(kind="invoke_element", element_id="missing")
        if len(seen) == 2:
            assert "NOT EXECUTED" in history[-1] and not b.events
            return ViewRequest(mode="both", region=(0, 100, 700, 380))
        if len(seen) == 3:
            assert "星舟" in screen and "e6" in screen
            return Action(kind="invoke_element", element_id="e6")
        assert "星舟预览已打开" in screen
        return Action(kind="done", result="ok")

    agent = Agent(backend=b, ocr=b, brain=SimpleNamespace(decide=think), output_dir=tmp_path)
    records = agent.run("preview")
    assert [r.action.kind for r in records] == [
        "invoke_element",
        "observe",
        "invoke_element",
        "done",
    ]
    assert b.events == ["星舟/预览"] and records[-1].ok
    assert server._step_result(records[0]).startswith("NOT EXECUTED")
    assert server._step_result(records[1]) == "ok"


def test_standalone_stops_on_uncertain_delivery(tmp_path):
    b = Desktop("receipt")
    decide = Mock(return_value=Action(kind="invoke_element", element_id="e1"))
    records = Agent(
        backend=b, ocr=b, brain=SimpleNamespace(decide=decide), output_dir=tmp_path
    ).run("proof")
    assert server._step_result(records[0]).startswith("UNVERIFIED")
    assert len(records) == 1 and b.events == ["生成校样"]
    decide.assert_called_once()


def test_observation_decision_not_accepted_as_legacy_input(monkeypatch):
    data = '{"kind":"observe","mode":"ocr","query":"next","region":[-20,3,40,10]}'
    monkeypatch.setattr(
        httpx,
        "post",
        lambda *a, **kw: httpx.Response(
            200,
            json={"choices": [{"message": {"content": data}}]},
            request=httpx.Request("POST", "http://test"),
        ),
    )
    decision = Brain(base_url="http://test", api_key="", model="test").decide(
        task="a", history=[], screen="..."
    )
    assert isinstance(decision, ViewRequest) and decision.region == (-20, 3, 40, 10)
    with pytest.raises(ValueError):
        parse_action(data)


@pytest.mark.parametrize("mode", ["list", "read", "locate"])
def test_read_only_window_tools_preserve_frame_and_refs(tmp_path, monkeypatch, mode):
    b, agent = harness("button", tmp_path, monkeypatch)
    b.frame_identity = lambda: 1
    server.observe()
    snap = server._snapshot
    frames = VisionFrames()
    frames.capture(b)
    token = frames.last_id
    monkeypatch.setattr(server, "_interaction", SimpleNamespace(frames=frames))
    monkeypatch.setitem(
        sys.modules,
        "src.app_switch",
        SimpleNamespace(list_windows=lambda q: "windows 1/1", find_window=lambda t: 7),
    )
    monkeypatch.setitem(sys.modules, "src.window_probe", SimpleNamespace(locate=lambda *a: "found"))
    monkeypatch.setitem(
        sys.modules, "src.background", SimpleNamespace(background_controls=lambda *a, **kw: "ok")
    )
    mcp = FastMCP("test")
    register(mcp, lambda: agent, Mock(), server._disarm)
    call(mcp, "windows", mode=mode, title="Doc", query="test")
    assert server._snapshot is snap and frames.last_id == token
    b.frame_identity = lambda: 2
    with pytest.raises(RuntimeError, match="geometry"):
        frames.map_points(b, token, [[10, 10]])
    call(mcp, "windows", mode="invoke", title="Doc", query="ok")
    assert server._snapshot is not snap


def test_lookup_failure_can_be_reconsidered_from_a_current_image(monkeypatch, tmp_path):
    backend, _ = harness("button", tmp_path, monkeypatch)
    backend.frame_identity = lambda: 5
    frames = VisionFrames()
    frames.capture(backend)
    token = frames.last_id
    monkeypatch.setattr(
        server, "_interaction", SimpleNamespace(frames=frames, mouse=SimpleNamespace(held=False))
    )
    result = server.act(kind="click", target="不存在")
    assert result.startswith("NOT EXECUTED")
    assert frames.map_points(backend, token, [(1, 1)])
    assert not backend.events
    assert server.act(kind="click", target="导出").startswith("executed")
    assert not frames.last_id


def test_standalone_no_blind_retry_on_keyboard_timeout(tmp_path):
    backend = Desktop("button")
    backend.press = Mock(side_effect=TimeoutError("reply lost"))
    decide = Mock(return_value=Action(kind="key", keys=["enter"]))
    records = Agent(
        backend=backend, ocr=backend, brain=SimpleNamespace(decide=decide), output_dir=tmp_path
    ).run("demo")
    backend.press.assert_called_once()
    assert len(records) == 1 and records[-1].failure == "unverified"


def test_standalone_stops_on_repeated_miss_without_new_evidence(tmp_path):
    backend = Desktop("button")
    decide = Mock(return_value=Action(kind="invoke_element", element_id="e800"))
    backend.observe = lambda: Observation()
    records = Agent(
        backend=backend, ocr=backend, brain=SimpleNamespace(decide=decide), output_dir=tmp_path
    ).run("demo")
    assert len(records) == 2 and all(r.failure == "not_executed" for r in records)
    assert not backend.events


def test_both_keeps_native_evidence_if_visual_service_fails(tmp_path, monkeypatch):
    b, agent = harness("form", tmp_path, monkeypatch)
    b.search = Mock(side_effect=RuntimeError("recognizer unavailable"))
    text = server.observe(mode="both")
    assert "set_value" in text and "Native results only" in text
    assert "recognizer unavailable" not in text
    assert "保存为草稿" in server.act(kind="set_value", target="e1", text="草稿")
    assert len(b.events) == 1 and agent.view._before is not None


@pytest.mark.parametrize("exc", [PermissionError, InterruptedError])
def test_both_never_treats_stop_or_denial_as_partial_evidence(tmp_path, monkeypatch, exc):
    b, _ = harness("button", tmp_path, monkeypatch)
    b.capture = Mock(side_effect=exc("denied"))
    with pytest.raises(exc):
        server.observe(mode="both")
    assert server._snapshot == Observation() and not b.events


def test_physical_click_timeout_is_unknown_after_dispatch(tmp_path, monkeypatch):
    b, _ = harness("ocr", tmp_path, monkeypatch)
    b.click_current = Mock(side_effect=TimeoutError("lost ack"))
    result = server.act(kind="click", target="更新使用说明")
    assert result.startswith("UNVERIFIED")
    b.click_current.assert_called_once()


def test_preflight_miss_keeps_model_in_control(tmp_path, monkeypatch):
    b, _ = harness("moved", tmp_path, monkeypatch)
    old = b.search

    def disappear(image, origin, needle):
        return [] if b.moved else old(image, origin, needle)

    b.search = disappear
    result = server.act(kind="click", target="下一步")
    assert result.startswith("NOT EXECUTED") and not b.events


def test_multi_query_both_channels_one_observation(monkeypatch, tmp_path):
    backend, _ = harness("mixed", tmp_path, monkeypatch)
    view = server.observe(mode="both", query="预览|星舟")
    assert "预览" in view and "星舟" in view and "长河" not in view
    assert backend.captures == 1 and backend.serial == 2


def test_named_background_invoke_normalizes_only_unambiguous_labels(monkeypatch, tmp_path):
    _, agent = harness("button", tmp_path, monkeypatch)
    invoke = Mock(return_value="executed")
    monkeypatch.setitem(
        sys.modules,
        "src.app_switch",
        SimpleNamespace(list_windows=Mock(), find_window=lambda title: 55),
    )
    monkeypatch.setitem(sys.modules, "src.window_probe", SimpleNamespace(locate=Mock()))
    monkeypatch.setitem(sys.modules, "src.background", SimpleNamespace(background_controls=invoke))
    mcp = FastMCP("background")
    register(mcp, lambda: agent, Mock(), Mock())
    assert "NOT EXECUTED" in call(mcp, "windows", mode="invoke", title="Board", text="X", query="Y")
    assert "NOT EXECUTED" in call(mcp, "windows", mode="set_value", title="Board", text="X")
    invoke.assert_not_called()
    assert "executed" in call(mcp, "windows", mode="invoke", title="Board", text="X")
    assert invoke.call_count == 1
    assert invoke.call_args.kwargs["query"] == "X" and not invoke.call_args.kwargs["text"]
