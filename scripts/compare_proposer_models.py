"""Manual eval: compare proposer phrasing across Gemini models.

Runs the proposer's phrasing prompt through gemini-3.1-flash-lite and
gemini-3.5-flash for a handful of fixed scenarios so we can eyeball quality
and latency before picking a model. Requires GOOGLE_API_KEY / GEMINI_API_KEY
and network access (hits the Gemini API). Not a CI unit test.

Usage:
    python -m scripts.compare_proposer_models
"""

from __future__ import annotations

import json
import os
import time

from dotenv import load_dotenv

load_dotenv(".env")

from google import genai  # noqa: E402

from ai_agent.gemini_config import subagent_config  # noqa: E402
from ai_agent.proposer import (  # noqa: E402
    _PHRASING_INSTRUCTION,
    _RESPONSE_SCHEMA,
    _parse_response,
)
from ai_agent.slot_preferences import build_phrasing  # noqa: E402

MODELS = ["gemini-3.1-flash-lite", "gemini-3.5-flash"]


def _opt(slot_id: int, tech_id: int, name: str, when: str) -> dict:
    return {
        "slot_id": slot_id,
        "technician_id": tech_id,
        "tech_name": name,
        "when_human": when,
    }


# 5 scenarios: (label, preferences, partial_match, options[])
# NOTE: phrasing names a TIME only — the technician is assigned automatically
# and never spoken until after booking. tech_name here is ignored by phrasing.
SCENARIOS = [
    (
        "1. Exact match — Tuesday afternoon, two distinct times",
        "Tuesday afternoon",
        False,
        [
            _opt(137, 4, "Maria Rodriguez", "Tue Jun 16, 1pm-3pm"),
            _opt(158, 4, "Maria Rodriguez", "Tue Jun 23, 1pm-3pm"),
        ],
    ),
    (
        "2. No preference — two distinct times",
        "any",
        False,
        [
            _opt(101, 1, "Mark Lopez", "Sat Jun 13, 9-11am"),
            _opt(105, 3, "James Williams", "Sat Jun 13, 1pm-3pm"),
        ],
    ),
    (
        "3. Partial match — caller wanted morning, none available",
        "morning",
        True,
        [
            _opt(210, 2, "Sarah Chen", "Fri Jun 13, 1pm-3pm"),
            _opt(245, 8, "Linda Thompson", "Sun Jun 15, 5pm-7pm"),
        ],
    ),
    (
        "4. Single option only",
        "weekday after 5pm",
        False,
        [
            _opt(312, 7, "Robert Singh", "Wed Jun 17, 5pm-7pm"),
        ],
    ),
    (
        "5. Weekend request — partial, weekdays offered",
        "this weekend",
        True,
        [
            _opt(401, 6, "Emily Johnson", "Mon Jun 15, 9-11am"),
            _opt(402, 11, "Brandon Lee", "Tue Jun 16, 1pm-3pm"),
        ],
    ),
]


def phrasing_for_model(
    client: genai.Client, model: str, options: list, prefs: str, partial: bool
) -> tuple[str, int]:
    # Mirror production: strip tech_name so the phrasing model only sees the
    # time. The caller picks a time; the technician is assigned automatically.
    payload = {
        "preferences": prefs,
        "partial_match": partial,
        "options": [{"when_human": o["when_human"]} for o in options],
    }
    started = time.time()
    resp = client.models.generate_content(
        model=model,
        contents=json.dumps(payload, indent=2),
        config=subagent_config(
            system_instruction=_PHRASING_INSTRUCTION,
            response_mime_type="application/json",
            response_schema=_RESPONSE_SCHEMA,
            temperature=0.0,
        ),
    )
    ms = int((time.time() - started) * 1000)
    parsed = _parse_response(resp)
    text = (parsed or {}).get("phrasing", "<no phrasing>") if parsed else "<parse fail>"
    return text, ms


def main() -> int:
    api_key = os.environ.get("GOOGLE_API_KEY") or os.environ.get("GEMINI_API_KEY")
    if not api_key:
        print("GOOGLE_API_KEY / GEMINI_API_KEY not set")
        return 1
    client = genai.Client(api_key=api_key)

    for label, prefs, partial, options in SCENARIOS:
        print(f"\n{'=' * 72}\n{label}")
        print(f"  preferences={prefs!r} partial_match={partial}")
        print(f"  [python fallback] {build_phrasing(options, prefs, partial_match=partial)}")
        for model in MODELS:
            try:
                text, ms = phrasing_for_model(client, model, options, prefs, partial)
                print(f"  [{model}] ({ms} ms) {text}")
            except Exception as exc:  # noqa: BLE001
                print(f"  [{model}] ERROR: {exc}")
    print(f"\n{'=' * 72}\nDone.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
