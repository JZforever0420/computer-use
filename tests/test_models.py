"""Pure-logic tests: tree rendering, action parsing, config loading."""

import json

import pytest

from src.brain import parse_action
from src.config import Config, load_config
from src.models import Element
from src.perception import render_tree


def test_render_tree_marks_disabled_and_focused():
    elements = [
        Element(id="e1", role="AXButton", name="Save", bounds=(10, 20, 80, 28)),
        Element(id="e2", role="AXTextField", name="Title", value="draft",
                bounds=(10, 60, 200, 24), focused=True),
        Element(id="e3", role="AXButton", name="Delete", enabled=False),
    ]
    text = render_tree(elements)
    assert 'e1 [AXButton] "Save" @ (10, 20, 80, 28)' in text
    assert 'value="draft"' in text and "(focused)" in text
    assert "(disabled)" in text


def test_parse_action_extracts_json_from_prose():
    action = parse_action('Sure, next: {"kind": "invoke_element", "element_id": "e7"}')
    assert action.kind == "invoke_element" and action.element_id == "e7"


def test_parse_action_rejects_non_json():
    with pytest.raises(ValueError):
        parse_action("I cannot do that.")


def test_parse_action_validates_kind():
    with pytest.raises(ValueError):
        parse_action('{"kind": "teleport", "x": 1}')


def test_config_defaults_and_env_key(monkeypatch, tmp_path):
    monkeypatch.setenv("MY_KEY", "secret")
    cfg_path = tmp_path / "config.json"
    cfg_path.write_text(json.dumps({
        "llm": {"api_key_env": "MY_KEY", "model": "m1"},
        "agent": {"max_steps": 3},
    }), encoding="utf-8")
    cfg = load_config(cfg_path)
    assert cfg.llm.model == "m1"
    assert cfg.agent.max_steps == 3
    assert cfg.resolved_api_key() == "secret"
    assert Config().llm.model == "qwen3-vl"
