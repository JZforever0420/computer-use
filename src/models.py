"""Core data models shared by perception, execution and the brain."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field


class Element(BaseModel):
    """One UI element from a structured accessibility tree (AX / UIA)."""

    id: str  # stable within one snapshot, e.g. "e12"
    role: str  # platform role: "AXButton" / "ButtonControl", "Edit", "Text", ...
    name: str = ""  # accessible name / title
    value: str = ""  # current value for editable elements
    bounds: tuple[int, int, int, int] = (0, 0, 0, 0)  # x, y, w, h in screen pixels
    enabled: bool = True
    focused: bool = False
    depth: int = 0
    parent_id: str | None = None
    actions: list[str] = Field(default_factory=list)  # e.g. ["press", "set_value"]


class Observation(BaseModel):
    """What the agent sees in one step."""

    source: Literal["tree", "visual"] = "tree"
    elements: list[Element] = Field(default_factory=list)
    screenshot_path: str | None = None  # set when visual fallback was used
    note: str = ""  # e.g. "tree empty, fell back to screenshot"


ActionKind = Literal[
    "invoke_element",  # press / activate a tree element by id (preferred)
    "set_value",  # set text of an editable element by id
    "click",  # coordinate fallback
    "type",  # type text at current focus
    "key",  # press keys, e.g. ["ctrl", "l"] or ["enter"]
    "scroll",  # scroll at a point
    "wait",
    "done",
]


class Action(BaseModel):
    kind: ActionKind
    element_id: str | None = None
    x: int | None = None
    y: int | None = None
    text: str | None = None
    keys: list[str] | None = None
    amount: int = 0  # scroll clicks (positive = down)
    seconds: float = 1.0  # for wait
    result: str | None = None  # for done


class StepRecord(BaseModel):
    step: int
    observation_source: str
    element_count: int
    action: Action
    ok: bool
    error: str | None = None
