"""Exercise the advertised contract through FastMCP, with no real desktop."""

import asyncio
import json
import sys
from unittest.mock import patch

import httpx
import pytest

from examples.skill_smoke import SCENARIOS, Desktop, definitions, play
from src import mcp_server as server
from src.agent import Agent
from src.models import Observation
from src.skill import INSTRUCTIONS


@pytest.fixture
def desktop(monkeypatch, tmp_path):
    def start(case):
        fake = Desktop(case)
        agent = Agent(backend=fake, ocr=fake, output_dir=tmp_path)
        agent.view.templates_dir = tmp_path
        monkeypatch.setattr(server, "_get_agent", lambda: agent)
        monkeypatch.setattr(server, "_arm", lambda a: None)
        monkeypatch.setattr(server, "_stop_event", agent.stop_event)
        monkeypatch.setattr(server, "_armed_until", 0)
        monkeypatch.setattr(server, "_snapshot", Observation())
        return fake

    return start


def call(name, **kwargs):
    result = asyncio.run(server.mcp.call_tool(name, kwargs))
    blocks = result[0] if isinstance(result, tuple) else result
    return blocks[0].text


def test_shared_skill_and_flat_schema():
    schemas = asyncio.run(definitions())
    fields = next(
        t["function"]["parameters"]["properties"] for t in schemas if t["function"]["name"] == "act"
    )
    assert INSTRUCTIONS and server.mcp.instructions == INSTRUCTIONS
    assert {"kind", "target", "check"} <= fields.keys()
    assert "action_json" not in fields


@pytest.mark.skipif(sys.platform != "win32", reason="Windows MCP registration")
def test_windows_tool_descriptions_only_advertise_registered_parameters():
    tools = {tool.name: tool for tool in asyncio.run(server.mcp.list_tools())}
    act = tools["act"]
    schema = act.inputSchema["properties"]
    assert "gesture" in tools and "sequence" in tools["gesture"].inputSchema["properties"]
    assert "gesture" in act.description and "buttons" in act.description
    assert "desktop pixels" in tools["observe"].description
    assert "macOS" not in tools["observe"].description
    assert "Mac" not in act.description and 'kind="batch"' in act.description
    for name in ("next_frame", "frame", "point", "end_point", "steps"):
        assert name in schema and name in act.description
    assert "control_name" not in schema
    assert {"drag", "batch"} <= set(schema["kind"]["anyOf"][0]["enum"])
    assert act.outputSchema is None
    assert "next_frame" in tools["gesture"].inputSchema["properties"]


@pytest.mark.skipif(sys.platform != "win32", reason="Windows MCP registration")
@pytest.mark.parametrize(
    "extra",
    [
        {"point": [20, 30]},
        {"control_name": "导出"},
        {"next_frame": True},
        {"steps": [{"kind": "click", "point": [1, 2], "target": "Example"}]},
    ],
)
def test_incomplete_image_arguments_never_dispatch_windows_input(desktop, extra):
    d = desktop("button")
    result = call("act", kind="click", target="导出", **extra)
    assert "NOT EXECUTED" in result and "Windows" in result
    assert not d.events and not d.captures


def test_direct_fill_and_submit_no_pixel_capture(desktop):
    d = desktop("form")
    result = call("act", kind="set_value", target="标题", text="测试✓", check="保存为草稿")
    assert "observed:" in result and "保存为草稿" in result
    result = call("act", kind="click", target="保存为草稿", check="草稿已保存")
    assert "草稿已保存" in result
    assert d.events == ["填写/测试✓", "保存为草稿"]
    assert d.captures == 0


def test_ambiguous_control_returns_group_labels_and_ref_without_acting(desktop):
    d = desktop("same-label")
    candidates = call("act", kind="click", target="预览")
    assert "NOT EXECUTED" in candidates and "合同" in candidates and "发票" in candidates
    assert not d.events and d.captures == 0
    ref = next(line.split()[0] for line in candidates.splitlines() if "发票" in line)
    assert "executed:" in call("act", kind="click", target=ref)
    assert "Stale" in call("act", kind="click", target=ref)
    assert d.events == ["发票/预览"]


def test_visual_refs_do_not_retarget_or_require_coordinates(desktop):
    d = desktop("negative")
    result = call("observe", query="本地草稿")
    old = next(line.split()[0] for line in result.splitlines() if "left of primary" in line)
    result = call("act", kind="click", target="本地草稿")
    ref = next(line.split()[0] for line in result.splitlines() if "left of primary" in line)
    assert ref != old and not d.events
    assert "Stale" in call("act", kind="click", target=old)
    assert "executed:" in call("act", kind="click", target=ref)
    assert d.events == [(-713, 145)]


def test_ocr_rechecks_after_hover_with_one_model_call(desktop):
    d = desktop("moved")
    result = call("act", kind="click", target="下一步")
    assert "2 attempt" in result
    assert d.events == [(643, 470)] and d.captures == 3


def test_naming_unverified_targets_does_not_bypass_gates(desktop):
    d = desktop("button")
    assert "BLOCKED" in call("act", kind="click", target="删除")
    assert "NOT EXECUTED" in call("act", kind="click", target="导")
    server._stop_event.set()
    assert "STOPPED" in call("act", kind="click", target="导出", force=True)
    assert "STOPPED" in call("observe", mode="pixels")
    assert not d.events and d.captures == 0


def test_check_unavailable_preserves_success(desktop):
    d = desktop("button")
    with patch.object(d, "capture", side_effect=OSError("missing")):
        result = call("act", kind="click", target="导出", check="不存在")
    assert result.startswith("executed:") and "unavailable" in result
    assert d.events == ["导出"]


@pytest.mark.parametrize("payload", [{"kind": "wait", "seconds": 0}, '{"kind":"wait","seconds":0}'])
def test_old_mcp_arguments_still_dispatch(desktop, payload):
    desktop("button")
    assert "executed: wait" in call("act", action_json=payload)


def test_synthetic_harness_rejects_truncation_even_with_parseable_call(tmp_path):
    def respond(request):
        msg = json.loads(request.content)
        assert msg["messages"][0]["content"] == INSTRUCTIONS
        answer = {
            "finish_reason": "length",
            "message": {
                "tool_calls": [
                    {
                        "id": "a",
                        "function": {
                            "name": "act",
                            "arguments": '{"kind":"click","target":"导出"}',
                        },
                    }
                ]
            },
        }
        return httpx.Response(200, json={"choices": [answer]})

    with httpx.Client(transport=httpx.MockTransport(respond), base_url="http://test/") as client:
        ok, history, reason = asyncio.run(play(client, "demo", [], SCENARIOS[0], tmp_path, 200))
    assert not ok and not history and "truncated" in reason


def test_tree_changes_are_compact_and_immediately_actionable(desktop):
    d = desktop("form")
    first = call("act", kind="set_value", target="标题", text="private notes")
    assert "保存为草稿" in first and "发送" not in first and "private notes" not in first
    ref = next(line.split()[0] for line in first.splitlines() if "保存为草稿" in line)
    second = call("act", kind="click", target=ref)
    assert "草稿已保存" in second and d.events == ["填写/private notes", "保存为草稿"]
    assert not d.captures


def test_missing_template_does_not_trigger_any_capture(desktop):
    d = desktop("button")
    assert "No saved icon" in call("observe", mode="icon", query="unknown")
    assert not d.captures


def test_repeated_labels_abstain_and_preserve_both_candidates(desktop):
    d = desktop("ambiguous")
    text = call("act", kind="click", target="确认")
    assert "NOT EXECUTED" in text and "v1" in text and "v2" in text
    assert not d.events


def test_check_status_still_requires_an_observation(desktop):
    d = desktop("button")
    text = call("act", kind="click", target="导出", check="已同步")
    assert "executed:" in text and "not seen" in text
    assert d.events == ["导出"]


def test_identical_nested_menu_and_button_resolve_once():
    from src.models import Element
    from src.skill import select

    parent = Element(
        id="e1", role="MenuItemControl", name="文件", bounds=(100, 420, 40, 32), actions=["press"]
    )
    button = Element(
        id="e2",
        role="ButtonControl",
        name="文件",
        bounds=parent.bounds,
        parent_id="e1",
        actions=["press"],
    )
    assert select(Observation(elements=[parent, button]), "click", "文件").id == "e2"
    for updates in [{"parent_id": None}, {"bounds": (200, 420, 40, 32)}]:
        with pytest.raises(ValueError):
            select(
                Observation(elements=[parent, button.model_copy(update=updates)]), "click", "文件"
            )


def test_readonly_wait_preserves_frame_for_fresh_zoom_but_not_press(monkeypatch, desktop):
    from types import SimpleNamespace
    from unittest.mock import Mock

    desktop("form")
    clear = Mock()
    monkeypatch.setattr(
        server,
        "_interaction",
        SimpleNamespace(mouse=SimpleNamespace(held=False), frames=SimpleNamespace(clear=clear)),
    )
    assert "executed: wait" in call("act", kind="wait", seconds=0)
    clear.assert_not_called()
    call("act", kind="set_value", target="标题", text="ok")
    clear.assert_called_once()


@pytest.mark.parametrize("kind, guidance", [("key", "focus"), ("wait", "seconds")])
def test_invalid_target_never_suggests_replacing_the_field(desktop, kind, guidance):
    d = desktop("form")
    args = {"keys": ["command", "down"]} if kind == "key" else {"seconds": 0.1}
    result = call("act", kind=kind, target="e1", **args)
    assert "NOT EXECUTED" in result and guidance in result
    assert "omit target" in result and "set_value" not in result
    assert not d.events and d.captures == 0
