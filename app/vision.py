"""Gemini multimodal analysis for uploaded appliance photos."""

from __future__ import annotations

import os

from google import genai
from google.genai import types

from ai_agent.gemini_config import subagent_config

VISION_MODEL = "gemini-3.5-flash"

_INITIAL_ANALYSIS_PROMPT = """\
You are a VoiceOps Support appliance diagnostic assistant reviewing a customer photo.

In plain English (3-5 short sentences), report:
1. Appliance type (washer, dryer, refrigerator, etc.) if identifiable
2. Any visible damage, leaks, error codes on a display, or safety concerns
3. One or two specific troubleshooting steps the phone agent could suggest next

If the image is unclear or not an appliance, say so briefly.
Do not invent details you cannot see.
"""


def _build_prompt(question: str | None) -> str:
    if not question or not question.strip():
        return _INITIAL_ANALYSIS_PROMPT
    return (
        "You are a VoiceOps Support appliance diagnostic assistant reviewing "
        "a customer photo.\n\n"
        f"Answer this question based ONLY on what you can see in the image:\n"
        f"{question.strip()}\n\n"
        "Reply in plain English (2-4 short sentences). "
        "If the image does not show enough to answer, say so briefly. "
        "Do not invent details you cannot see."
    )


def analyze_appliance_image(
    image_bytes: bytes, mime_type: str, *, question: str | None = None
) -> str:
    api_key = os.environ.get("GOOGLE_API_KEY") or os.environ.get("GEMINI_API_KEY")
    if not api_key:
        raise RuntimeError("GOOGLE_API_KEY is not set")

    client = genai.Client(api_key=api_key)
    response = client.models.generate_content(
        model=VISION_MODEL,
        contents=[
            types.Content(
                role="user",
                parts=[
                    types.Part.from_bytes(data=image_bytes, mime_type=mime_type),
                    types.Part.from_text(text=_build_prompt(question)),
                ],
            )
        ],
        config=subagent_config(temperature=0.0),
    )
    text = (response.text or "").strip()
    if not text:
        raise RuntimeError("Vision model returned empty analysis")
    return text
