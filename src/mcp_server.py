"""MCP server: expose tree-first desktop control to Claude Code / Desktop.

Tools:
  observe()          - dump the current accessibility tree (read-only)
  run_task(task)     - run the observe/decide/act loop until done or budget
  act(action_json)   - execute one action against the current snapshot

Run:  python -m src.mcp_server   (stdio transport)
"""

from __future__ import annotations

import threading
from pathlib import Path

from mcp.server.fastmcp import FastMCP

from .agent import Agent
from .backends import create_backend
from .brain import Brain, parse_action
from .config import load_config
from .hotkey import HotkeyStop, parse_combo
from .overlay import create_overlay
from .perception import render_tree
from .safety import SafetyPolicy

mcp = FastMCP("computer-use")
_config = load_config()
_backend = None
_agent: Agent | None = None
_overlay = None
_hotkey: HotkeyStop | None = None


def _get_backend():
    global _backend
    if _backend is None:
        _backend = create_backend()
    return _backend


def _get_indicator():
    """Start the overlay + Esc stop listener once, on first use."""
    global _overlay, _hotkey
    if _config.indicator.overlay and _overlay is None:
        _overlay = create_overlay()
        _overlay.start()
        _hotkey = HotkeyStop(combo=parse_combo(_config.indicator.hotkey),
                             on_stop=_stop_event.set)
        _hotkey.start()
    return _overlay


_stop_event = threading.Event()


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
            overlay=_get_indicator(),
            stop_event=_stop_event,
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
    element_bounds = (0, 0, 0, 0)
    if action.element_id:
        for el in _get_backend().snapshot():
            if el.id == action.element_id:
                element_name = el.name
                element_bounds = el.bounds
                break
    assessment = agent.safety.assess(action, element_name=element_name)
    if assessment.level.value == "high" and not force:
        return (f"BLOCKED by safety policy: {assessment.reason}. "
                "Ask the user to confirm, then re-issue with force=True.")
    if agent.overlay is not None:
        if action.kind == "invoke_element" and element_bounds != (0, 0, 0, 0):
            agent.overlay.highlight(element_bounds, element_name)
        elif action.kind == "click" and action.x is not None and action.y is not None:
            agent.overlay.ripple(action.x, action.y)
        agent.overlay.banner(f"computer-use act: {action.kind}"
                             + (f" {element_name}" if element_name else ""))
    agent._execute(action)
    return f"executed: {action.model_dump_json(exclude_none=True)}"


if __name__ == "__main__":
    mcp.run()
