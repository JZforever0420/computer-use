"""Config loading: JSON file + environment variable override for API keys."""

from __future__ import annotations

import json
import os
from pathlib import Path

from pydantic import BaseModel, Field


class LLMConfig(BaseModel):
    provider: str = "openai-compatible"  # label only; endpoint is what matters
    base_url: str = "http://localhost:11434"
    api_key: str = ""  # falls back to api_key_env
    api_key_env: str = "COMPUTER_USE_API_KEY"
    model: str = "qwen3-vl"
    temperature: float = 0.0


class AgentConfig(BaseModel):
    max_steps: int = 50
    output_dir: str = ".computer-use"
    stop_file: str = ".computer-use/STOP"
    use_visual_fallback: bool = True


class SafetyConfig(BaseModel):
    enabled: bool = True  # high-risk actions require second confirmation


class IndicatorConfig(BaseModel):
    overlay: bool = True  # show highlight / ripple / banner while acting
    hotkey: str = "esc"  # global stop hotkey


class Config(BaseModel):
    llm: LLMConfig = Field(default_factory=LLMConfig)
    agent: AgentConfig = Field(default_factory=AgentConfig)
    safety: SafetyConfig = Field(default_factory=SafetyConfig)
    indicator: IndicatorConfig = Field(default_factory=IndicatorConfig)

    def resolved_api_key(self) -> str:
        return self.llm.api_key or os.environ.get(self.llm.api_key_env, "")


def load_config(path: str | Path | None = None) -> Config:
    if path is None:
        for candidate in ("config.json", "config.example.json"):
            if Path(candidate).exists():
                path = candidate
                break
    if path is None:
        return Config()
    with open(path, encoding="utf-8") as fh:
        return Config.model_validate(json.load(fh))
