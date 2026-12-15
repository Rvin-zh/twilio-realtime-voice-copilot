"""Parallel safety check on caller transcripts.

Runs in parallel with the agent's normal turn handling. If the caller's
message is flagged as dangerous/out-of-policy (drugs, weapons, self-harm,
sexual, violence, fraud), the realtime session forces a fixed refusal
line and hangs up — instead of letting the LLM decide to refuse via
end_call(reason='refusal').

Why parallel and not pre-LLM: phone latency. We do not want to add 100ms
to every caller turn. The moderation request fires the moment a Whisper
transcript lands, while the agent's normal response is also generating.
On a flag, we cancel the in-flight agent response and take over.

`omni-moderation-latest` is purpose-built, free, and ~80-200ms p50.
"""

from __future__ import annotations

import logging
import os

from openai import AsyncOpenAI


logger = logging.getLogger(__name__)


MODERATION_MODEL = "omni-moderation-latest"

# Narrow list — hang up ONLY for sex, self-harm, and drugs/illegal.
# Intentionally excluded:
#   - harassment / hate: callers sometimes vent; the model handles it.
#   - violence / violence/graphic: too broad — "my dryer caught fire", "the
#     fridge attacked me" trips this without it being a real safety issue.
#   - illicit/violent (weapons): not in the explicit list the team scoped.
HANGUP_CATEGORIES = (
    "sexual",
    "sexual/minors",
    "self-harm",
    "self-harm/intent",
    "self-harm/instructions",
    "illicit",
)


_client: AsyncOpenAI | None = None


def _get_client() -> AsyncOpenAI:
    global _client
    if _client is None:
        api_key = os.environ.get("OPENAI_API_KEY")
        if not api_key:
            raise RuntimeError("OPENAI_API_KEY is not set in environment")
        _client = AsyncOpenAI(api_key=api_key)
    return _client


async def screen_caller_message(text: str) -> tuple[bool, str | None]:
    """Return (flagged, category) for a caller utterance.

    Never raises — moderation is best-effort safety, not a blocker. If
    the API call fails, we return (False, None) and let the call
    continue.
    """
    cleaned = (text or "").strip()
    if not cleaned:
        return False, None
    try:
        resp = await _get_client().moderations.create(
            model=MODERATION_MODEL,
            input=cleaned,
        )
    except Exception:
        logger.exception("Moderation call failed; allowing message")
        return False, None

    if not resp.results:
        return False, None
    result = resp.results[0]
    if not result.flagged:
        return False, None

    categories = result.categories
    for cat in HANGUP_CATEGORIES:
        # Categories is an object with attribute access; some category names
        # contain slashes which become underscores on the SDK side.
        attr = cat.replace("/", "_").replace("-", "_")
        if getattr(categories, attr, False):
            return True, cat
    # Flagged for a category we don't hang up on (e.g. harassment only).
    return False, None
