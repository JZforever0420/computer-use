"""Agent: observe -> decide -> act loop with a stop file and step budget."""

from __future__ import annotations

import time
from pathlib import Path

from .backends import create_backend
from .brain import Brain
from .models import Action, StepRecord
from .perception import render_tree


class Agent:
    def __init__(
        self,
        *,
        brain: Brain,
        backend=None,
        max_steps: int = 50,
        output_dir: Path = Path(".computer-use"),
        stop_file: Path | None = None,
        use_visual_fallback: bool = True,
    ) -> None:
        self.brain = brain
        self.backend = backend or create_backend()
        self.max_steps = max_steps
        self.output_dir = output_dir
        self.stop_file = stop_file
        self.use_visual_fallback = use_visual_fallback

    def _stopped(self) -> bool:
        return self.stop_file is not None and self.stop_file.exists()

    def _execute(self, action: Action) -> None:
        b = self.backend
        if action.kind == "invoke_element":
            assert action.element_id
            b.invoke(action.element_id)
        elif action.kind == "set_value":
            assert action.element_id and action.text is not None
            b.set_value(action.element_id, action.text)
        elif action.kind == "click":
            assert action.x is not None and action.y is not None
            b.click(action.x, action.y)
        elif action.kind == "type":
            assert action.text is not None
            b.type_text(action.text)
        elif action.kind == "key":
            assert action.keys
            b.press(action.keys)
        elif action.kind == "scroll":
            assert action.x is not None and action.y is not None
            b.scroll(action.x, action.y, action.amount)
        elif action.kind == "wait":
            time.sleep(action.seconds)
        elif action.kind == "done":
            return
        else:  # pragma: no cover - pydantic Literal guards this
            raise ValueError(f"unknown action kind: {action.kind}")

    def run(self, task: str) -> list[StepRecord]:
        self.output_dir.mkdir(parents=True, exist_ok=True)
        records: list[StepRecord] = []
        history: list[str] = []
        for step in range(1, self.max_steps + 1):
            if self._stopped():
                records.append(
                    StepRecord(step=step, observation_source="stopped",
                               element_count=0, action=Action(kind="done", result="stopped by user"),
                               ok=False, error="stop file present")
                )
                break
            observation = self.backend.observe()
            if observation.source == "visual" and self.use_visual_fallback:
                shot = self.output_dir / f"step-{step}.png"
                self.backend.screenshot(shot)
                observation.screenshot_path = str(shot)
                screen = (
                    f"(accessibility tree empty; screenshot saved to {shot})\n"
                    "No elements available. Use coordinate actions (click / type / key) "
                    "based on the screenshot, or wait and retry."
                )
            else:
                screen = render_tree(observation.elements)
            try:
                action = self.brain.decide(task=task, screen=screen, history=history)
            except Exception as exc:
                records.append(
                    StepRecord(step=step, observation_source=observation.source,
                               element_count=len(observation.elements), action=Action(kind="wait"),
                               ok=False, error=f"brain error: {exc}")
                )
                break
            if action.kind == "done":
                records.append(
                    StepRecord(step=step, observation_source=observation.source,
                               element_count=len(observation.elements), action=action, ok=True)
                )
                break
            try:
                self._execute(action)
                ok, error = True, None
            except Exception as exc:
                ok, error = False, str(exc)
            records.append(
                StepRecord(step=step, observation_source=observation.source,
                           element_count=len(observation.elements), action=action,
                           ok=ok, error=error)
            )
            history.append(
                f"step {step}: {action.model_dump_json(exclude_none=True)}"
                + (f" -> FAILED: {error}" if error else "")
            )
            if not ok:
                # One retry with fresh observation is enough; persistent
                # failures usually mean a stale element id.
                pass
        return records
