"""Core data models shared by perception, execution and the brain."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field, model_validator


class Element(BaseModel):
    """One UI element from a structured accessibility tree (AX / UIA)."""

    id: str  # stable within one snapshot, e.g. "e12"
    role: str  # platform role: "AXButton" / "ButtonControl", "Edit", "Text", ...
    name: str = ""  # accessible name / title
    aliases: list[str] = Field(default_factory=list)  # visible labels nested in a control
    value: str = ""  # current value for editable elements
    bounds: tuple[int, int, int, int] = (0, 0, 0, 0)  # x, y, w, h in screen pixels
    enabled: bool = True
    focused: bool = False
    depth: int = 0
    parent_id: str | None = None
    actions: list[str] = Field(default_factory=list)  # e.g. ["press", "set_value"]


class Target(BaseModel):
    ref: str = ""
    source: Literal["control", "ocr", "icon"]
    label: str
    center: tuple[int, int]
    element_id: str | None = None
    region: tuple[int, int, int, int] | None = None


ViewMode = Literal["auto", "tree", "both", "pixels", "icon", "ocr", "cursor"]


class Observation(BaseModel):
    """What the agent sees in one step."""

    source: Literal["tree", "visual", "both"] = "tree"
    elements: list[Element] = Field(default_factory=list)
    targets: list[Target] = Field(default_factory=list)
    truncated: bool = False
    screenshot_path: str | None = None  # set when visual fallback was used
    note: str = ""  # e.g. "tree empty, fell back to screenshot"


ActionKind = Literal[
    "invoke_element",  # press / activate a tree element by id (preferred)
    "set_value",  # set text of an editable element by id
    "move",  # verify a hover target without clicking
    "drag",  # one same-window drag, only with a guarded pair of frame points
    "click",  # coordinate fallback
    "type",  # type text at current focus
    "key",  # press keys, e.g. ["ctrl", "l"] or ["enter"]
    "scroll",  # scroll at a point
    "wait",
    "done",
]


Gesture = Literal["left", "right", "middle", "double", "triple"]


class Action(BaseModel):
    kind: ActionKind
    gesture: Gesture | None = None
    element_id: str | None = None
    target: str | None = None  # text expected under the pointer
    x: int | None = None
    y: int | None = None
    text: str | None = None
    keys: list[str] | None = None
    amount: int = 0  # scroll clicks (positive = down)
    seconds: float = Field(1.0, ge=0, le=300, allow_inf_nan=False)
    result: str | None = None  # for done

    @model_validator(mode="after")
    def validate_arguments(self):
        # Legacy ID clicks follow the same safety checks as native invocations.
        if self.kind == "click" and self.element_id:
            if self.x is not None or self.y is not None or self.target:
                raise ValueError("Use either an element ID or a coordinate target, not both")
            self.kind = "invoke_element"
        if self.gesture and self.kind not in ("click", "invoke_element"):
            raise ValueError("gesture is only valid for click actions")
        if self.kind in ("invoke_element", "set_value") and not self.element_id:
            raise ValueError("element_id is required")
        if self.kind in ("click", "move", "drag", "scroll") and (self.x is None or self.y is None):
            raise ValueError("x and y are required")
        if self.kind in ("type", "set_value") and self.text is None:
            raise ValueError("text is required")
        if self.kind == "key" and self.keys:
            self.keys = ["space" if k == " " else k.lower() if len(k) > 1 else k for k in self.keys]
        if self.kind == "key" and (not self.keys or not all(k.strip() for k in self.keys)):
            raise ValueError("keys must contain at least one key")
        if self.kind == "scroll" and not self.amount:
            raise ValueError("amount must be nonzero (positive scrolls down)")
        return self


class ViewRequest(BaseModel):
    """A standalone model may request new evidence without issuing an input action."""

    kind: Literal["observe"] = "observe"
    mode: ViewMode = "auto"
    query: str = ""
    region: tuple[int, int, int, int] | None = None
    limit: int | None = Field(None, ge=1, le=200)
    positions: bool = False


class StepRecord(BaseModel):
    step: int
    observation_source: str
    element_count: int
    action: Action | ViewRequest
    ok: bool
    error: str | None = None
    feedback: str = ""
    failure: Literal["not_executed", "unverified"] | None = None
