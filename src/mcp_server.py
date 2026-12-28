"""MCP server: expose tree-first desktop control to Claude Code / Desktop.

Tools:
  observe()          - dump the current accessibility tree (read-only)
  run_task(task)     - run the observe/decide/act loop until done or budget
  act(action_json)   - execute one action against the current snapshot

Run:  python -m src.mcp_server   (stdio transport)
"""

from __future__ import annotations

from pathlib import Path

from mcp.server.fastmcp import FastMCP

from .agent import Agent
from .backends import create_backend
from .brain import Brain, parse_action
from .config import load_config
from .perception import render_tree
from .safety import SafetyPolicy

mcp = FastMCP("computer-use")
_config = load_config()
_backend = None
_agent: Agent | None = None


def _get_backend():
    global _backend
    if _backend is None:
        _backend = create_backend()
    return _backend


def _get_agent() -> Agent:
    global _agent
    if _agent is None:
        brain = Brain(
            base_url=_config.llm.base_url,
            api_key=_config.resolved_api_key(),
            model=_config.llm.model,
            temperature=_config.llm.temperature,
        )
        _agent = Agent(
            brain=brain,
            backend=_get_backend(),
            max_steps=_config.agent.max_steps,
            output_dir=Path(_config.agent.output_dir),
            stop_file=Path(_config.agent.stop_file),
            use_visual_fallback=_config.agent.use_visual_fallback,
            safety=SafetyPolicy(enabled=_config.safety.enabled),
            # No confirmer: high-risk actions are rejected and reported in
            # the run log; the calling agent asks the user, then re-issues
            # via act(..., force=True).
        )
    return _agent


@mcp.tool()
def observe() -> str:
    """Return the current accessibility tree as text (read-only, no actions)."""
    elements = _get_backend().snapshot()
    if not elements:
        return "(accessibility tree empty on this screen)"
    return render_tree(elements)


@mcp.tool()
def run_task(task: str) -> str:
    """Run a desktop task autonomously: observe -> decide -> act until done."""
    records = _get_agent().run(task)
    lines = []
    for r in records:
        status = "ok" if r.ok else f"FAILED: {r.error}"
        lines.append(f"step {r.step} [{r.observation_source}, {r.element_count} elements] "
                     f"{r.action.model_dump_json(exclude_none=True)} -> {status}")
    return "\n".join(lines)


@mcp.tool()
def act(action_json: str, force: bool = False) -> str:
    """Execute one action JSON against the current snapshot (no model call).

    High-risk actions are blocked unless force=True; only set force after
    the user has explicitly confirmed the action in the conversation.

    Examples: {"kind": "invoke_element", "element_id": "e12"},
              {"kind": "click", "x": 200, "y": 150}
    """
    action = parse_action(action_json)
    agent = _get_agent()
    element_name = ""
    if action.element_id:
        for el in _get_backend().snapshot():
            if el.id == action.element_id:
                element_name = el.name
                break
    assessment = agent.safety.assess(action, element_name=element_name)
    if assessment.level.value == "high" and not force:
        return (f"BLOCKED by safety policy: {assessment.reason}. "
                "Ask the user to confirm, then re-issue with force=True.")
    agent._execute(action)
    return f"executed: {action.model_dump_json(exclude_none=True)}"


if __name__ == "__main__":
    mcp.run()
