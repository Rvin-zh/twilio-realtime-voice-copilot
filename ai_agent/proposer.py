"""Appointment-options sub-agent.

DB lookup + preference ranking run in Python; gemini-3.5-flash polishes
phrasing by default. Sync wrapper — Realtime dispatcher runs this via
asyncio.to_thread.
"""

import json
import logging
import os
from typing import Any

from google import genai
from google.genai import types

from ai_agent.gemini_config import subagent_config
from ai_agent.slot_preferences import build_phrasing, rank_slots_for_preferences
from ai_agent.tools import find_technicians


logger = logging.getLogger(__name__)


# Phrasing via gemini-3.5-flash (ranking is done in Python; no tool calling).
# Set PROPOSER_USE_GEMINI=false to use Python build_phrasing only.
PROPOSER_MODEL = "gemini-3.5-flash"

_RESPONSE_SCHEMA = types.Schema(
    type=types.Type.OBJECT,
    properties={
        "phrasing": types.Schema(type=types.Type.STRING),
    },
    required=["phrasing"],
)

_PHRASING_INSTRUCTION = """\
You receive pre-selected appointment options (already ranked). Write ONE brief
natural sentence for a phone agent to read aloud verbatim. Include the day and
time for each option. Do NOT mention any technician or name — the caller is
choosing a time only; a technician is assigned automatically. Do NOT change the
times. End with a short question like "Which works better?". If partial_match is
true, briefly acknowledge the preference wasn't exact.
"""


def propose_appointment_options(
    zip_code: str,
    appliance: str,
    preferences: str | None = None,
) -> dict[str, Any]:
    """Pick up to 2 appointment options for the caller.

    Returns phrasing (read aloud) plus options with slot_id / technician_id
    for book_appointment / reschedule_appointment.
    """
    tech_result = find_technicians(
        zip_code, appliance, max_slots_per_tech=None, days_ahead=14
    )
    techs = tech_result.get("technicians") or []
    if not techs:
        logger.info("Proposer: no techs for %s in %s", appliance, zip_code)
        return {
            "phrasing": (
                "Unfortunately we don't have any technicians covering "
                "that zip code right now."
            ),
            "options": [],
        }

    options, partial_match = rank_slots_for_preferences(
        techs, preferences, zip_code, limit=2
    )
    if not options:
        return {
            "phrasing": "I don't see any open appointments in the next two weeks.",
            "options": [],
        }

    phrasing = _phrasing_with_gemini(options, preferences, partial_match=partial_match)

    logger.info(
        "Proposer: %d option(s) for %s in %s (partial=%s) — phrasing=%r",
        len(options),
        appliance,
        zip_code,
        partial_match,
        phrasing,
    )
    return {"phrasing": phrasing, "options": options}


def _phrasing_with_gemini(
    options: list[dict[str, Any]],
    preferences: str | None,
    *,
    partial_match: bool,
) -> str:
    fallback = build_phrasing(options, preferences, partial_match=partial_match)
    use_gemini = os.environ.get("PROPOSER_USE_GEMINI", "true").strip().lower() not in (
        "0",
        "false",
        "no",
    )
    if not use_gemini:
        return fallback
    api_key = os.environ.get("GOOGLE_API_KEY") or os.environ.get("GEMINI_API_KEY")
    if not api_key:
        return fallback

    # Strip tech_name so the phrasing model cannot name a technician — the
    # caller picks a time only (tech is revealed post-booking).
    phrasing_options = [{"when_human": o["when_human"]} for o in options]
    user_payload = {
        "preferences": (preferences or "").strip() or "any",
        "partial_match": partial_match,
        "options": phrasing_options,
    }
    client = genai.Client(api_key=api_key)
    try:
        response = client.models.generate_content(
            model=PROPOSER_MODEL,
            contents=json.dumps(user_payload, indent=2),
            config=subagent_config(
                system_instruction=_PHRASING_INSTRUCTION,
                response_mime_type="application/json",
                response_schema=_RESPONSE_SCHEMA,
                temperature=0.0,
            ),
        )
    except Exception:
        logger.exception("Proposer phrasing call failed; using Python fallback")
        return fallback

    payload = _parse_response(response)
    if isinstance(payload, dict) and payload.get("phrasing"):
        return str(payload["phrasing"]).strip()
    return fallback


def _parse_response(response: Any) -> dict | None:
    parsed = getattr(response, "parsed", None)
    if isinstance(parsed, dict):
        return parsed
    text = getattr(response, "text", None)
    if not text:
        return None
    cleaned = text.strip()
    if cleaned.startswith("```"):
        cleaned = cleaned.strip("`")
        if cleaned.lower().startswith("json"):
            cleaned = cleaned[4:].lstrip()
    try:
        obj = json.loads(cleaned)
    except (json.JSONDecodeError, TypeError):
        logger.warning("Proposer non-JSON response: %r", text[:200])
        return None
    return obj if isinstance(obj, dict) else None
