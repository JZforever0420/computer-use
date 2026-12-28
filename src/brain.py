"""Brain: LLM decision loop over a single OpenAI-compatible endpoint.

Any provider exposing /v1/chat/completions works (Ollama, OpenAI,
Anthropic-compatible gateways, local servers). The model receives the
rendered accessibility tree and must reply with one JSON action; the
agent prefers element actions (invoke_element / set_value) and only
falls back to coordinates when the target is not in the tree.
"""

from __future__ import annotations

import json
import re

import httpx

from .models import Action

_SYSTEM_PROMPT = """You are a desktop automation agent. You see the current UI as a
list of accessibility-tree elements, one per line:
  e12 [Button] "Save" @ (120, 340, 80, 28)
Element ids (e1, e2, ...) are valid only for the current screen.

Reply with exactly one JSON object, no markdown, no explanation:
  {"kind": "invoke_element", "element_id": "e12"}
  {"kind": "set_value", "element_id": "e3", "text": "hello"}
  {"kind": "click", "x": 200, "y": 150}        (only if target is not in the tree)
  {"kind": "type", "text": "hello"}
  {"kind": "key", "keys": ["ctrl", "l"]}
  {"kind": "scroll", "x": 400, "y": 300, "amount": 3}
  {"kind": "wait", "seconds": 1}
  {"kind": "done", "result": "short summary of what was accomplished"}

Rules:
- Prefer invoke_element / set_value over coordinates.
- One action per reply. After each action you will see a fresh screen.
- If the task is complete, reply with done.
- Self-check before irreversible actions (delete, send, pay, overwrite,
  sign out, format): re-observe first and make sure the target element
  and its name match the task exactly. If unsure, reply with wait
  instead of acting. Never type passwords, API keys or payment details
  unless the task explicitly provides them.
"""


class Brain:
    def __init__(
        self,
        *,
        base_url: str,
        api_key: str,
        model: str,
        temperature: float = 0.0,
        timeout: float = 120.0,
    ) -> None:
        self._url = base_url.rstrip("/") + "/v1/chat/completions"
        self._headers = {"Authorization": f"Bearer {api_key}"}
        self._model = model
        self._temperature = temperature
        self._timeout = timeout

    def decide(self, *, task: str, screen: str, history: list[str]) -> Action:
        messages = [{"role": "system", "content": _SYSTEM_PROMPT}]
        if history:
            messages.append(
                {"role": "user", "content": "Previous steps:\n" + "\n".join(history)}
            )
        messages.append(
            {
                "role": "user",
                "content": f"Task: {task}\n\nCurrent screen:\n{screen}\n\nNext action (JSON only):",
            }
        )
        resp = httpx.post(
            self._url,
            headers=self._headers,
            json={
                "model": self._model,
                "temperature": self._temperature,
                "messages": messages,
            },
            timeout=self._timeout,
        )
        resp.raise_for_status()
        content = resp.json()["choices"][0]["message"]["content"]
        return parse_action(content)


def parse_action(content: str) -> Action:
    """Extract the first JSON object from a model reply and validate it."""
    match = re.search(r"\{.*\}", content, re.DOTALL)
    if not match:
        raise ValueError(f"no JSON action in model reply: {content[:200]!r}")
    try:
        data = json.loads(match.group(0))
    except json.JSONDecodeError as exc:
        raise ValueError(f"invalid JSON action: {match.group(0)[:200]!r}") from exc
    return Action.model_validate(data)
