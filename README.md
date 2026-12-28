# computer-use

Tree-first hybrid computer use agent for desktop and app automation
(Windows 11 + macOS). Perception reads the native accessibility tree
first (Windows UI Automation / macOS Accessibility); screenshots and
local vision strategies are only a fallback for targets the tree cannot
see (Electron apps, canvas UIs, games).

## Why tree-first

Pure-vision agents pay a screenshot + grounding inference on every step
and still guess coordinates. A structured tree gives the model element
names, roles, states and exact bounds — cheaper, faster, and precise.
Element actions (`invoke` / `set_value`) go through the native APIs, so
no pixel coordinates are needed for tree-visible targets.

## Architecture

```
task ──► Agent loop ──► Brain (LLM, OpenAI-compatible endpoint)
              ▲              │ one JSON action per step
              │              ▼
         Perception ◄── Execution
         (AX / UIA tree)  (element actions first,
              │            pyautogui coordinate fallback)
              └── visual fallback (screenshot + local strategies)
```

- `src/models.py` — Element / Action / Observation data models
- `src/perception.py` — perception interface + tree rendering for the model
- `src/execution.py` — execution interface
- `src/backends/` — Windows (UIA via `uiautomation`) and macOS (AX via pyobjc)
- `src/brain.py` — LLM decision loop over any `/v1/chat/completions` endpoint
- `src/agent.py` — observe → decide → act loop, stop file, step budget
- `src/visual.py` — pluggable visual fallback strategies + screenshot diff
- `src/mcp_server.py` — MCP tools: `observe`, `run_task`, `act`

## Visual fallback: keep local vision light

Local vision only does cheap locating and feedback; understanding and
decision-making stay with the model. Strategy chain, cheapest first:

1. **Screenshot diff** — pixel-level change detection, zero model cost,
   tells whether an action worked.
2. **Template matching** — OpenCV `matchTemplate` for stable UI chrome.
3. **OCR** — local OCR (e.g. PP-OCR) finds text candidates; the model
   picks among candidates instead of reasoning over raw pixels.
4. **Model vision** — a VLM (cloud or local API) grounds the target.
   Heavy local vision (segmentation models, local grounding VLMs) is
   deliberately *not* the default: its cost rivals model inference, so
   it only makes sense under offline / privacy constraints.

## Quick start

```bash
uv venv --python 3.13
uv pip install -e ".[dev]"

# Read-only smoke test: dump the current accessibility tree
python -m examples.observe --screenshot

# Run a task (needs an LLM endpoint; see config.example.json)
cp config.example.json config.json   # edit base_url / model / api key
python -m examples.run_task "open Notepad and type hello"

# Stop a run any time: create the stop file
touch .computer-use/STOP
```

## MCP

```bash
python -m src.mcp_server
```

Register it in Claude Code / Claude Desktop as a stdio MCP server named
`computer-use`. Tools: `observe` (read-only tree dump), `run_task`
(autonomous loop), `act` (single action against the current snapshot).

## Platform notes

- **Windows 11**: verified — UIA tree read + screenshot work. Foreground
  window is traversed first; desktop chrome fills the remaining budget.
- **macOS**: implemented against the AX API (pyobjc), not yet verified on
  hardware. Requires Accessibility permission for the host process
  (System Settings > Privacy & Security > Accessibility).
- Electron / self-drawn UIs expose almost no tree nodes (observed with
  Claude Desktop on Windows); those targets go through the visual
  fallback by design.

## Tests

```bash
python -m pytest -q
```
