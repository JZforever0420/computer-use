"""Agent: observe -> decide -> act loop with safety gating and audit log.

High-risk actions (see safety.py) pause for a second confirmation via
the injected ``confirmer`` callback; a refusal stops the run. Every step
is appended to ``<output_dir>/audit.jsonl``.
"""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path

from .backends import create_backend
from .brain import Brain
from .models import Action, StepRecord
from .perception import render_tree
from .safety import RiskAssessment, SafetyPolicy

Confirmer = Callable[[Action, RiskAssessment], bool]


def _deny_all(action: Action, assessment: RiskAssessment) -> bool:
    """Default confirmer: never approve high-risk actions."""
    return False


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
        safety: SafetyPolicy | None = None,
        confirmer: Confirmer | None = None,
        overlay=None,
        stop_event: threading.Event | None = None,
        ocr=None,  # OcrLocator; used when the accessibility tree is empty
    ) -> None:
        self.brain = brain
        self.backend = backend or create_backend()
        self.max_steps = max_steps
        self.output_dir = output_dir
        self.stop_file = stop_file
        self.use_visual_fallback = use_visual_fallback
        self.safety = safety or SafetyPolicy()
        self.confirmer = confirmer or _deny_all
        self.overlay = overlay
        self.stop_event = stop_event or threading.Event()
        self.ocr = ocr

    def _stop_reason(self) -> str | None:
        if self.stop_event.is_set():
            return "stopped by Esc hotkey"
        if self.stop_file is not None and self.stop_file.exists():
            return "stop file present"
        return None

    def _audit(self, record: StepRecord, risk: RiskAssessment | None = None) -> None:
        entry = {
            "ts": datetime.now(timezone.utc).isoformat(),
            "step": record.step,
            "source": record.observation_source,
            "action": record.action.model_dump(exclude_none=True),
            "risk": risk.level.value if risk else "safe",
            "risk_reason": risk.reason if risk else "",
            "ok": record.ok,
            "error": record.error,
        }
        with open(self.output_dir / "audit.jsonl", "a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False) + "\n")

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
            stop_reason = self._stop_reason()
            if stop_reason:
                record = StepRecord(step=step, observation_source="stopped",
                                    element_count=0,
                                    action=Action(kind="done", result=stop_reason),
                                    ok=False, error=stop_reason)
                records.append(record)
                self._audit(record)
                break
            observation = self.backend.observe()
            if observation.source == "visual" and self.use_visual_fallback:
                shot = self.output_dir / f"step-{step}.png"
                self.backend.screenshot(shot)
                observation.screenshot_path = str(shot)
                if self.ocr is not None:
                    # Local OCR first: the model picks among text candidates
                    # instead of guessing coordinates from raw pixels.
                    texts = self.ocr.recognize(shot)
                    listing = "\n".join(
                        f'"{t["text"]}" @ {t["center"]}' for t in texts
                    ) or "(no text recognized)"
                    screen = (
                        f"(accessibility tree empty; OCR text from screenshot "
                        f"{shot}):\n{listing}\n\n"
                        "Click the center coordinates of the matching text, "
                        "or use type/key actions."
                    )
                else:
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
                record = StepRecord(step=step, observation_source=observation.source,
                                    element_count=len(observation.elements),
                                    action=Action(kind="wait"),
                                    ok=False, error=f"brain error: {exc}")
                records.append(record)
                self._audit(record)
                break
            if action.kind == "done":
                record = StepRecord(step=step, observation_source=observation.source,
                                    element_count=len(observation.elements),
                                    action=action, ok=True)
                records.append(record)
                self._audit(record)
                break
            element_name = ""
            element_bounds = (0, 0, 0, 0)
            if action.element_id:
                for el in observation.elements:
                    if el.id == action.element_id:
                        element_name = el.name
                        element_bounds = el.bounds
                        break
            assessment = self.safety.assess(action, element_name=element_name)
            if assessment.level.value == "high" and not self.confirmer(action, assessment):
                record = StepRecord(step=step, observation_source=observation.source,
                                    element_count=len(observation.elements), action=action,
                                    ok=False, error=f"blocked by safety policy: {assessment.reason}")
                records.append(record)
                self._audit(record, assessment)
                break
            if self.overlay is not None:
                if action.kind == "invoke_element" and element_bounds != (0, 0, 0, 0):
                    self.overlay.cursor(element_bounds[0] + element_bounds[2] // 2,
                                        element_bounds[1] + element_bounds[3] // 2)
                    self.overlay.highlight(element_bounds, element_name)
                    time.sleep(0.3)  # let the user see the target before it acts
                elif action.kind == "click" and action.x is not None and action.y is not None:
                    self.overlay.cursor(action.x, action.y)
                    self.overlay.ripple(action.x, action.y)
                self.overlay.banner(
                    f"computer-use step {step}: {action.kind}"
                    + (f" {element_name}" if element_name else "")
                    + "  |  Esc to stop"
                )
            try:
                self._execute(action)
                ok, error = True, None
            except Exception as exc:
                ok, error = False, str(exc)
            record = StepRecord(step=step, observation_source=observation.source,
                                element_count=len(observation.elements), action=action,
                                ok=ok, error=error)
            records.append(record)
            self._audit(record, assessment)
            history.append(
                f"step {step}: {action.model_dump_json(exclude_none=True)}"
                + (f" -> FAILED: {error}" if error else "")
            )
        return records
