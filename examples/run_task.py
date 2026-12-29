"""Run a desktop task from the CLI.

Usage:
  python -m examples.run_task "open Notepad and type hello" [--config config.json]

Requires a configured LLM endpoint (see config.example.json). Stop a run
any time with Esc (global hotkey) or by creating the stop file
(default .computer-use/STOP).
"""

from __future__ import annotations

import argparse
import sys
import threading
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.agent import Agent
from src.backends import create_backend
from src.brain import Brain
from src.config import load_config
from src.edge import EdgeView
from src.hotkey import HotkeyStop, parse_combo
from src.models import Action
from src.overlay import create_overlay
from src.safety import RiskAssessment, SafetyPolicy
from src.visual import OcrLocator


def _confirm(action: Action, assessment: RiskAssessment) -> bool:
    print(f"\n[SAFETY] high-risk action blocked: {assessment.reason}")
    print(f"  action: {action.model_dump_json(exclude_none=True)}")
    answer = input("  Approve and execute? [y/N] ").strip().lower()
    return answer in ("y", "yes")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("task", help="natural-language desktop task")
    parser.add_argument("--config", default=None)
    args = parser.parse_args()

    cfg = load_config(args.config)
    brain = Brain(
        base_url=cfg.llm.base_url,
        api_key=cfg.resolved_api_key(),
        model=cfg.llm.model,
        temperature=cfg.llm.temperature,
    )
    stop_event = threading.Event()
    overlay = hotkey = None
    if cfg.indicator.overlay:
        overlay = create_overlay(cfg.indicator.hotkey)
        overlay.start()
    if parse_combo(cfg.indicator.hotkey):
        hotkey = HotkeyStop(combo=parse_combo(cfg.indicator.hotkey), on_stop=stop_event.set)
        hotkey.start()
    try:
        backend = create_backend()
        agent = Agent(
            brain=brain,
            backend=backend,
            view=EdgeView(
                backend,
                enabled=cfg.agent.use_visual_fallback,
                max_items=cfg.agent.max_items,
                templates_dir=Path(cfg.agent.templates_dir),
                ocr=OcrLocator(engine=cfg.agent.ocr_engine, max_width=cfg.agent.ocr_max_width),
            ),
            max_steps=cfg.agent.max_steps,
            output_dir=Path(cfg.agent.output_dir),
            stop_file=Path(cfg.agent.stop_file),
            use_visual_fallback=cfg.agent.use_visual_fallback,
            safety=SafetyPolicy(enabled=cfg.safety.enabled),
            confirmer=_confirm,
            overlay=overlay,
            stop_event=stop_event,
        )
        for record in agent.run(args.task):
            status = "ok" if record.ok else f"FAILED: {record.error}"
            print(
                f"step {record.step} [{record.observation_source}] "
                f"{record.action.model_dump_json(exclude_none=True)} -> {status}"
            )
    finally:
        if hotkey:
            hotkey.stop()
        if overlay:
            overlay.stop()


if __name__ == "__main__":
    main()
