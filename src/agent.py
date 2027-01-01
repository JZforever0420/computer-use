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
from datetime import UTC, datetime
from pathlib import Path

from .backends import create_backend
from .brain import Brain
from .edge import EdgeView
from .execution import PointerRequired, TargetUnavailable
from .models import Action, Observation, StepRecord, Target, ViewRequest
from .pointer_guard import PointerGuard, pointer_identity
from .safety import RiskAssessment, SafetyPolicy
from .targeting import point_and_verify, target_at

Confirmer = Callable[[Action, RiskAssessment], bool]


def _deny_all(action: Action, assessment: RiskAssessment) -> bool:
    """Default confirmer: never approve high-risk actions."""
    return False


class Agent:
    def __init__(
        self,
        *,
        brain: Brain | None = None,
        backend=None,
        max_steps: int = 50,
        output_dir: Path = Path(".computer-use"),
        stop_file: Path | None = None,
        use_visual_fallback: bool = True,
        safety: SafetyPolicy | None = None,
        confirmer: Confirmer | None = None,
        overlay=None,
        stop_event: threading.Event | None = None,
        ocr=None,
        view: EdgeView | None = None,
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
        if hasattr(self.backend, "stop_check"):
            self.backend.stop_check = self._stop_reason
        self.view = view or EdgeView(self.backend, ocr=ocr, enabled=use_visual_fallback)
        self.pointer_guard = PointerGuard(use_visual=self.view.enabled)

    def _stop_reason(self) -> str | None:
        if self.stop_event.is_set():
            source = getattr(self, "stop_source", None)
            if source in (
                "physical_input",
                "pointer_motion",
                "held_input",
                "window_changed",
                "interrupted",
            ):
                return "stopped by " + source.replace("_", " ")
            return "stopped by hotkey"
        if self.stop_file is not None and self.stop_file.exists():
            return "stop file present"
        return None

    def _audit(self, record: StepRecord, risk: RiskAssessment | None = None) -> None:
        self.output_dir.mkdir(parents=True, exist_ok=True)
        entry = {
            "ts": datetime.now(UTC).isoformat(),
            "step": record.step,
            "source": record.observation_source,
            "action": record.action.model_dump(exclude_none=True, exclude={"text", "query"}),
            "risk": risk.level.value if risk else "safe",
            "risk_reason": risk.reason if risk else "",
            "ok": record.ok,
            "error": record.error,
            "failure": record.failure,
            "feedback": record.feedback,
        }
        with open(self.output_dir / "audit.jsonl", "a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False) + "\n")

    def _execute(self, action: Action, obs: Observation) -> str | None:
        b = self.backend
        if action.kind == "set_value":
            assert action.element_id and action.text is not None
            return b.set_value(action.element_id, action.text)
        elif action.kind == "click":
            assert action.x is not None and action.y is not None
            b.click(action.x, action.y)
        elif action.kind == "type":
            assert action.text is not None
            if action.element_id:
                return b.type_text(action.text, element_id=action.element_id)
            return b.type_text(action.text)
        elif action.kind == "key":
            assert action.keys
            b.press(action.keys)
        elif action.kind == "scroll":
            assert action.x is not None and action.y is not None
            if hasattr(b, "scroll_target"):
                b.scroll_target(action, self.view, obs)
            else:
                b.scroll(action.x, action.y, action.amount)
        elif action.kind == "wait":
            self._wait(action.seconds)
        elif action.kind == "done":
            return
        else:  # pragma: no cover - pydantic Literal guards this
            raise ValueError(f"unknown action kind: {action.kind}")

    def _wait(self, seconds: float) -> None:
        if reason := self._stop_reason():
            raise InterruptedError(reason)
        end = time.monotonic() + seconds
        while (remaining := end - time.monotonic()) > 0:
            if self._stop_reason():
                raise InterruptedError(self._stop_reason())
            self.stop_event.wait(min(0.05, remaining))

    def _indicate(self, action: Action, el) -> None:
        if self.overlay is None:
            return
        label = {
            "invoke_element": "点击",
            "set_value": "填写",
            "type": "输入",
            "key": "按键",
            "click": "点击",
            "move": "定位",
            "drag": "拖动",
            "wait": "等待",
            "scroll": "滚动",
        }
        self.overlay.banner(f"正在使用电脑  ·  {label[action.kind]}")
        if el and el.bounds[2] > 0 and el.bounds[3] > 0:
            x, y, w, h = el.bounds
            self.overlay.cursor(x + w // 2, y + h // 2)
            self.overlay.highlight(el.bounds, el.name)
            self._wait(0.16)
        elif action.kind in ("click", "move", "drag", "scroll"):
            self.overlay.cursor(action.x, action.y)
            self._wait(0.16)

    def perform(
        self,
        action: Action,
        obs: Observation,
        *,
        step: int = 1,
        force: bool = False,
        require_target: bool = False,
        native_only: bool = False,
        frame_target=None,
        before_motion: Callable[[], None] | None = None,
    ) -> StepRecord:
        """One gated action, shared by direct MCP calls and autonomous runs."""
        record = StepRecord(
            step=step,
            observation_source=obs.source,
            element_count=len(obs.elements),
            action=action,
            ok=False,
        )
        el = next((e for e in obs.elements if e.id == action.element_id), None)
        target = frame_target or target_at(action, obs)
        name = target.label if target else (" ".join([el.name, *el.aliases]) if el else "")
        assessment = self.safety.assess(action, element_name=name)
        dispatched = False

        def before_press():
            nonlocal dispatched
            dispatched = True

        pending = (
            action.kind not in ("wait", "done", "move") and self.pointer_guard.point is not None
        )
        try:
            if action.kind == "move":
                self.pointer_guard.clear()
            if reason := self._stop_reason():
                raise InterruptedError(reason)
            if action.kind == "drag" and (
                frame_target is None or frame_target.destination is None or force
                or frame_target.center != (action.x, action.y)
                or not hasattr(self.backend, "drag_current")
            ):
                raise TargetUnavailable("Drag requires two verified Mac frame points.")
            if require_target and action.kind == "click" and target is None:
                raise TargetUnavailable(
                    "No observed target at the proposed point. No click. Inspect another view or control."
                )
            if action.kind in ("invoke_element", "set_value") and (not el or not el.enabled):
                raise TargetUnavailable(
                    "Missing, stale or disabled element. Check current controls."
                )
            if (
                assessment.level.value == "high"
                and not force
                and not self.confirmer(action, assessment)
            ):
                raise PermissionError(f"blocked by safety policy: {assessment.reason}")
            if action.kind != "done":
                if action.kind != "wait" and hasattr(self.backend, "check_access"):
                    permitted = (
                        self.backend.drop_label() if hasattr(self.backend, "drop_label") else ""
                    )
                    if (
                        permitted
                        and action.kind == "click"
                        and action.gesture in (None, "left")
                        and target
                        and target.label.strip() == permitted
                    ):
                        from .window_access import verified_label_point

                        point = action.x, action.y
                        identity = pointer_identity(self.backend, point)
                        exact = verified_label_point(self, point, permitted)
                        if identity != pointer_identity(self.backend, point):
                            raise RuntimeError("Focus or click target changed during label lookup.")
                        if exact != (action.x, action.y) and any(
                            abs(x - y) > 5 for x, y in zip(exact, (action.x, action.y), strict=True)
                        ):
                            raise PermissionError(
                                "Target moved. Inspect the navigation label again."
                            )
                    else:
                        self.backend.check_access("control")
                self._indicate(action, el)
                if reason := self._stop_reason():
                    raise InterruptedError(reason)
                if action.kind != "wait" and hasattr(self.backend, "check_foreground"):
                    self.backend.check_foreground()
                    if hasattr(self.backend, "guard_sheet_action"):
                        self.backend.guard_sheet_action(
                            action, batch=native_only, frame=frame_target is not None, force=force
                        )
                # Permissions, the model and the overlay can all take time.
                # Never move the cursor back to cover up a stale landing.
                if pending:
                    self.pointer_guard.check(self.backend)
                    self._wait(0)
                    # A new hover starts only after verifying the old landing.
                    # A blocked move or an unsupported AXPress can leave the
                    # pointer at the new target, invalidating the old anchor.
                    destination = None
                    if action.kind in ("click", "drag") or (
                        action.kind == "scroll" and frame_target is not None
                    ):
                        destination = (action.x, action.y)
                    elif action.kind == "invoke_element" and (
                        getattr(self.backend, "moves_pointer_on_invoke", False) is True
                    ):
                        x, y, w, h = el.bounds
                        if min(w, h) > 0:
                            destination = x + w // 2, y + h // 2
                    if destination is not None and destination != self.pointer_guard.point:
                        self.pointer_guard.clear()
                        pending = False
                # A prepared action can go stale even during the indicator delay.
                # Its caller may only veto the motion, never change its target.
                if before_motion is not None:
                    before_motion()
                    self._wait(0)
                if action.kind == "scroll" and frame_target is not None:
                    dispatched = True
                    self.backend.scroll(
                        action.x, action.y, action.amount,
                        verify=lambda: frame_target.verify(self.backend, (action.x, action.y)),
                    )
                elif action.kind == "drag":
                    start = frame_target.center
                    destination = frame_target.destination
                    if not pending:
                        self.backend.move_to(*start)
                        self._wait(0.085)

                    def verify_drag():
                        destination.verify(self.backend, destination.center, wait=self._wait)
                        frame_target.verify(self.backend, start, wait=self._wait)
                        if self.backend.position() != start:
                            raise TargetUnavailable("Pointer moved before drag. No press.")
                        self._wait(0)
                        before_press()

                    self.backend.drag_current(destination.center, verify=verify_drag)
                    if self.overlay:
                        self.overlay.ripple(*destination.center)
                    record.feedback = "Released. Inspect the actual placement in a fresh image before continuing."
                elif action.kind in ("click", "move") and hasattr(self.backend, "move_to"):
                    record.feedback = point_and_verify(
                        self.view,
                        (action.x, action.y),
                        target,
                        click=action.kind == "click",
                        gesture=action.gesture,
                        wait=self._wait,
                        overlay=self.overlay,
                        pointer_guard=self.pointer_guard,
                        before_press=before_press,
                    )
                elif action.kind == "invoke_element":
                    x, y, w, h = el.bounds
                    center = (x + w // 2, y + h // 2)
                    try:
                        if action.gesture and action.gesture != "left":
                            raise PointerRequired("Physical gesture requested")
                        dispatched = True
                        self.backend.invoke(el.id)
                    except PointerRequired:
                        dispatched = False
                        if native_only:
                            raise RuntimeError(
                                "Batch halted. Native button action unavailable."
                            ) from None
                        if min(w, h) <= 0:
                            raise TargetUnavailable("Control has no clickable bounds") from None
                        if pending:
                            self.pointer_guard.check(self.backend)
                            self._wait(0)
                        target = Target(
                            source="control", label=el.name, element_id=el.id, center=center
                        )
                        record.feedback = point_and_verify(
                            self.view,
                            center,
                            target,
                            click=True,
                            gesture=action.gesture,
                            wait=self._wait,
                            overlay=self.overlay,
                            pointer_guard=self.pointer_guard,
                            before_press=before_press,
                        )
                    else:
                        if self.overlay and min(w, h) > 0:
                            self.overlay.ripple(*center)
                else:
                    dispatched = action.kind != "wait"
                    record.feedback = self._execute(action, obs) or ""
                if pending:
                    self.pointer_guard.clear()
            record.ok = True
        except Exception as exc:  # noqa: BLE001 - backend errors must reach the audit log
            if action.kind in ("move", "drag"):
                self.pointer_guard.clear()
            record.error = str(exc)
            if isinstance(exc, TargetUnavailable):
                record.failure = "not_executed"
            elif dispatched:
                record.failure = "unverified"
        self._audit(record, assessment)
        return record

    def run(self, task: str) -> list[StepRecord]:
        if self.brain is None:
            raise RuntimeError("Configure a decision model to use run_task")
        records: list[StepRecord] = []
        history: list[str] = []
        inspect = None
        last_miss = None
        try:
            for step in range(1, self.max_steps + 1):
                obs = Observation()
                try:
                    if reason := self._stop_reason():
                        raise InterruptedError(reason)
                    if self.overlay:
                        self.overlay.banner("正在使用电脑  ·  观察")
                    if inspect is None:
                        obs, screen = self.view.read()
                    else:
                        obs, screen = self.view.read(**inspect.model_dump(exclude={"kind"}))
                        inspect = None
                    if reason := self._stop_reason():
                        raise InterruptedError(reason)
                    if self.overlay:
                        self.overlay.banner("正在使用电脑  ·  思考")
                    action = self.brain.decide(task=task, screen=screen, history=history)
                except Exception as exc:  # noqa: BLE001 - log provider errors and halt the run
                    reason = self._stop_reason()
                    record = StepRecord(
                        step=step,
                        observation_source="stopped" if reason else obs.source,
                        element_count=len(obs.elements),
                        action=Action(kind="done", result=reason)
                        if reason
                        else Action(kind="wait"),
                        ok=False,
                        error=reason or f"observation or model error: {exc}",
                    )
                    records.append(record)
                    self._audit(record)
                    break
                if isinstance(action, ViewRequest):
                    # The next decision receives the requested evidence, not an
                    # unrelated auto snapshot that invalidates its element ids.
                    inspect = action
                    record = StepRecord(
                        step=step,
                        observation_source=obs.source,
                        element_count=len(obs.elements),
                        action=action,
                        ok=True,
                    )
                    self._audit(record)
                else:
                    record = self.perform(action, obs, step=step, require_target=True)
                records.append(record)
                if action.kind == "done" or self._stop_reason():
                    break
                if not record.ok:
                    # Replanning is allowed only when disposition is known. A
                    # timeout after dispatch must never cause an automatic replay.
                    if record.failure != "not_executed":
                        break
                    miss = (action, screen)
                    if last_miss == miss:
                        break
                    last_miss = miss
                    outcome = f"NOT EXECUTED: {record.error}"
                else:
                    last_miss = None
                    outcome = record.feedback or ("requested view" if inspect else "executed")
                history.append(
                    f"step {step}: {action.model_dump_json(exclude_none=True)} -> {outcome}"
                )
        finally:
            if self.overlay:
                self.overlay.dismiss(0.35)
        return records
