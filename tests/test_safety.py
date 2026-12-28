"""Safety policy tests: dangerous actions are flagged, safe ones pass."""

import json

from src.agent import Agent
from src.models import Action, Element
from src.safety import RiskLevel, SafetyPolicy


def test_destructive_key_combos_are_high():
    policy = SafetyPolicy()
    for keys in (["alt", "f4"], ["ctrl", "shift", "delete"], ["win", "l"]):
        assert policy.assess(Action(kind="key", keys=keys)).level == RiskLevel.HIGH


def test_sensitive_text_is_high():
    policy = SafetyPolicy()
    assert policy.assess(Action(kind="type", text="my password is hunter2")).level == RiskLevel.HIGH
    assert policy.assess(Action(kind="set_value", element_id="e1", text="rm -rf /")).level == RiskLevel.HIGH


def test_dangerous_element_name_is_high():
    policy = SafetyPolicy()
    action = Action(kind="invoke_element", element_id="e5")
    assert policy.assess(action, element_name="Delete").level == RiskLevel.HIGH
    assert policy.assess(action, element_name="Save").level == RiskLevel.SAFE


def test_safe_actions_pass():
    policy = SafetyPolicy()
    assert policy.assess(Action(kind="invoke_element", element_id="e1")).level == RiskLevel.SAFE
    assert policy.assess(Action(kind="click", x=10, y=20)).level == RiskLevel.SAFE
    assert policy.assess(Action(kind="type", text="hello world")).level == RiskLevel.SAFE


def test_disabled_policy_allows_everything():
    policy = SafetyPolicy(enabled=False)
    assert policy.assess(Action(kind="key", keys=["alt", "f4"])).level == RiskLevel.SAFE


class _FakeBackend:
    def __init__(self):
        self.executed = []

    def observe(self):
        from src.models import Observation
        return Observation(source="tree", elements=[
            Element(id="e1", role="ButtonControl", name="Delete"),
        ])

    def invoke(self, element_id):
        self.executed.append(("invoke", element_id))

    def screenshot(self, path):
        raise AssertionError("should not be called")


class _FakeBrain:
    def __init__(self, actions):
        self._actions = iter(actions)

    def decide(self, *, task, screen, history):
        return next(self._actions)


def test_agent_blocks_high_risk_and_audits(tmp_path):
    backend = _FakeBackend()
    brain = _FakeBrain([Action(kind="invoke_element", element_id="e1")])
    agent = Agent(brain=brain, backend=backend, output_dir=tmp_path,
                  safety=SafetyPolicy(), confirmer=lambda a, r: False)
    records = agent.run("delete something")
    assert backend.executed == []  # never executed
    assert len(records) == 1 and records[0].ok is False
    assert "blocked by safety policy" in records[0].error
    audit = [json.loads(line) for line in (tmp_path / "audit.jsonl").read_text(encoding="utf-8").splitlines()]
    assert audit[0]["risk"] == "high" and audit[0]["ok"] is False


def test_agent_executes_after_confirmation(tmp_path):
    backend = _FakeBackend()
    brain = _FakeBrain([
        Action(kind="invoke_element", element_id="e1"),
        Action(kind="done", result="ok"),
    ])
    agent = Agent(brain=brain, backend=backend, output_dir=tmp_path,
                  safety=SafetyPolicy(), confirmer=lambda a, r: True)
    records = agent.run("delete something")
    assert backend.executed == [("invoke", "e1")]
    assert records[-1].action.kind == "done"
