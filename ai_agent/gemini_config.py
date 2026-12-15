"""Shared Gemini config for sub-agents (summarizer, proposer, vision).

OpenAI Realtime is the voice hot path — these helpers keep Flash-lite
calls fast with thinking_budget=0. Note: with tools attached, some Gemini
versions may still spend thought tokens; proposer avoids tools where possible.
"""

from google.genai import types


def subagent_config(**kwargs: object) -> types.GenerateContentConfig:
    """GenerateContentConfig with reasoning disabled for latency."""
    if "thinking_config" not in kwargs:
        kwargs["thinking_config"] = types.ThinkingConfig(thinking_budget=0)
    return types.GenerateContentConfig(**kwargs)
