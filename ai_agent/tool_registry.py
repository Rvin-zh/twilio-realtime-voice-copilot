"""Provider-agnostic tool registry.

`TOOL_REGISTRY` is the callable map the dispatcher invokes. `TOOL_SCHEMAS`
is a list of JSON-Schema dicts in OpenAI Realtime / Chat Completions tool
format — the same shape both APIs accept. The Gemini Live tree uses its
own `types.FunctionDeclaration` block (in `ai_agent/gemini_voice.py`);
this branch is OpenAI-only so the dict form is enough.

Two server-side injection sets:
- `TOOLS_NEEDING_CALLER` — model never sees `caller_phone`; we fill it
  from the Twilio session.
- `TOOLS_NEEDING_STREAM_SID` — same for the per-call `stream_sid`,
  used by Tier-3 image-upload tools to route uploads back to this call.
"""

from __future__ import annotations

from ai_agent.proposer import propose_appointment_options
from ai_agent.tools import (
    analyze_appliance_photo,
    book_appointment,
    cancel_appointment,
    check_upload_status,
    create_callback_ticket,
    get_troubleshooting_tips,
    lookup_appointment_by_phone,
    reschedule_appointment,
    send_upload_link,
)


TOOL_REGISTRY = {
    "propose_appointment_options": propose_appointment_options,
    "book_appointment": book_appointment,
    "lookup_appointment_by_phone": lookup_appointment_by_phone,
    "cancel_appointment": cancel_appointment,
    "reschedule_appointment": reschedule_appointment,
    "get_troubleshooting_tips": get_troubleshooting_tips,
    "create_callback_ticket": create_callback_ticket,
    "send_upload_link": send_upload_link,
    "check_upload_status": check_upload_status,
    "analyze_appliance_photo": analyze_appliance_photo,
}

TOOLS_NEEDING_CALLER = {
    "book_appointment",
    "lookup_appointment_by_phone",
    "cancel_appointment",
    "reschedule_appointment",
    "create_callback_ticket",
}

TOOLS_NEEDING_STREAM_SID = {
    "send_upload_link",
    "check_upload_status",
    "analyze_appliance_photo",
}


# OpenAI Realtime tool format. Each entry needs `type: "function"` plus
# name/description/parameters; Realtime extracts these into session.tools.
# The Chat Completions API accepts the same dicts wrapped one level
# deeper in `{"type": "function", "function": {...}}` — Realtime's flat
# form is what we want here.
TOOL_SCHEMAS = [
    {
        "type": "function",
        "name": "propose_appointment_options",
        "description": (
            "Find up to 2 appointment options for the caller. This is the "
            "ONLY tool to use for discovering available appointments — it "
            "runs a sub-agent that finds qualified techs, checks their "
            "slots, ranks by preference, and returns a ready-to-speak "
            "phrase. "
            "PRECONDITION: you MUST have asked the caller for their time "
            "preference BEFORE calling this. Acceptable values include "
            "any free-text answer ('morning', 'asap', 'weekday only', "
            "'after 5pm', 'tomorrow'), or 'any' when the caller has no "
            "preference. Never call this tool until you've asked and "
            "gotten an answer — even 'any time' counts as an answer. "
            "REQUIRED: in the SAME turn as this call, speak a brief "
            "filler line FIRST (e.g. \"Let me check what's available for "
            'you..." or "One moment, let me pull up the schedule...") '
            "and THEN invoke this function. The lookup takes 2-3 seconds; "
            "without a filler the caller hears dead silence. Never call "
            "this function without speaking first. "
            "Returns: `phrasing` (read this aloud VERBATIM — it's already "
            "formatted for speech AND, when there are no options, "
            "contains the SPECIFIC reason why, such as 'we don't have "
            "technicians covering that zip code'), and `options` (an "
            "array of {slot_id, technician_id, tech_name, when_human}). "
            "When the caller picks one, use the slot_id + technician_id "
            "from the matching option for book_appointment or "
            "reschedule_appointment. If options is empty, read `phrasing` "
            "aloud VERBATIM so the caller hears the specific reason, "
            "THEN offer a callback ticket — do not invent your own "
            "apology and do not skip the reason."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "zip_code": {
                    "type": "string",
                    "description": "Caller's 5-digit zip code.",
                },
                "appliance": {
                    "type": "string",
                    "description": (
                        "One of: refrigerator, washer, dryer, dishwasher, "
                        "oven, microwave, hvac."
                    ),
                },
                "preferences": {
                    "type": "string",
                    "description": (
                        "Free-text time preferences from the caller — e.g. "
                        "'morning', 'asap', 'weekday only', 'after 5pm', "
                        "'tomorrow'. Pass 'any' if the caller said they "
                        "have no preference. Pass exactly what the caller "
                        "said; the sub-agent interprets it. You MUST "
                        "capture this from the caller before calling — "
                        "never invent it."
                    ),
                },
            },
            "required": ["zip_code", "appliance", "preferences"],
        },
    },
    {
        "type": "function",
        "name": "book_appointment",
        "description": (
            "Book the chosen slot. ONLY call this AFTER the caller has "
            "verbally confirmed the appointment details (name, day, time, "
            "technician) with an explicit yes. The system already knows "
            "the caller's phone number; do not ask for it. Returns "
            "confirmation_code, when_human, tech_name, and tech_phone — "
            "read all of these back after booking; read tech_phone "
            "digit-by-digit."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "slot_id": {"type": "integer"},
                "technician_id": {"type": "integer"},
                "customer_name": {
                    "type": "string",
                    "description": "Caller's first and last name.",
                },
                "appliance": {"type": "string"},
                "symptom_summary": {
                    "type": "string",
                    "description": "One sentence summary of the issue.",
                },
                "zip_code": {
                    "type": "string",
                    "description": (
                        "Caller's 5-digit zip code — the same one you just "
                        "used in propose_appointment_options."
                    ),
                },
                "details": {
                    "type": "string",
                    "description": (
                        "REQUIRED. Pull together everything useful from "
                        "the call so the tech arrives prepared: brand if "
                        "mentioned, model number, what the caller already "
                        "tried during troubleshooting, any error codes / "
                        "noises / smells, prior repair, parking / gate "
                        "code / pets / accessibility notes. Combine into "
                        "one string, 1-3 sentences. If the caller "
                        "volunteered nothing specific, write a brief "
                        "recap of the symptom and any troubleshooting "
                        "steps you walked through — never leave this empty."
                    ),
                },
            },
            "required": [
                "slot_id",
                "technician_id",
                "customer_name",
                "appliance",
                "symptom_summary",
                "zip_code",
                "details",
            ],
        },
    },
    {
        "type": "function",
        "name": "lookup_appointment_by_phone",
        "description": (
            "Check existing scheduled appointments for the current caller. "
            "Call this when they ask about a previous booking, want to "
            "cancel, or want to reschedule. No arguments needed — the "
            "system already has the caller's phone number. Returns "
            "confirmation_code, when_human, tech_name, tech_phone, "
            "technician_id, and slot_id. Use technician_id/slot_id for "
            "cancel_appointment or reschedule_appointment; tech_phone may "
            "be read back to the caller (digit-by-digit) if they ask how "
            "to reach the tech."
        ),
        "parameters": {"type": "object", "properties": {}, "required": []},
    },
    {
        "type": "function",
        "name": "cancel_appointment",
        "description": (
            "Cancel an existing appointment. Frees the technician's time "
            "slot and marks the appointment cancelled. Call "
            "lookup_appointment_by_phone first to get the "
            "confirmation_code — never invent one. Confirm with the "
            "caller (read back the day/time/tech) BEFORE calling this; "
            "cancellation is final."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "confirmation_code": {
                    "type": "string",
                    "description": (
                        "The VOP-XXXXXX code returned by lookup_appointment_by_phone."
                    ),
                }
            },
            "required": ["confirmation_code"],
        },
    },
    {
        "type": "function",
        "name": "reschedule_appointment",
        "description": (
            "Move an existing appointment to a different time slot. Keeps "
            "the same confirmation_code so the caller doesn't need to "
            "remember a new one. Flow: 1) call lookup_appointment_by_phone "
            "to get the conf code and zip/appliance. 2) call "
            "propose_appointment_options with the zip + appliance + "
            "caller's new time preference. 3) read back the new day/time/"
            "tech and get verbal confirmation BEFORE calling this. 4) "
            "after rescheduling, read back the updated details and confirm "
            "with the caller. Returns new when_human, tech_name, "
            "tech_phone — if the technician changed, read the new "
            "tech_phone digit-by-digit."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "confirmation_code": {
                    "type": "string",
                    "description": "Existing appointment's conf code.",
                },
                "new_slot_id": {
                    "type": "integer",
                    "description": "slot_id of the new time window.",
                },
                "new_technician_id": {
                    "type": "integer",
                    "description": (
                        "Technician for the new slot. Can be the same as "
                        "the original or a different one."
                    ),
                },
            },
            "required": [
                "confirmation_code",
                "new_slot_id",
                "new_technician_id",
            ],
        },
    },
    {
        "type": "function",
        "name": "get_troubleshooting_tips",
        "description": (
            "Get 2-3 brand-safe troubleshooting steps for the given "
            "appliance + symptom. CALL THIS BEFORE saying ANY "
            "troubleshooting advice. NEVER invent steps from your own "
            "knowledge — only read back what this returns, ONE step per "
            "turn, waiting for the caller's response between steps. If "
            "the model is about to suggest anything to try, it should "
            "call this first."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "appliance": {"type": "string"},
                "symptom": {
                    "type": "string",
                    "description": (
                        "Short phrase describing the symptom, e.g. "
                        "'not cooling', 'leaking', 'no heat'."
                    ),
                },
            },
            "required": ["appliance", "symptom"],
        },
    },
    {
        "type": "function",
        "name": "create_callback_ticket",
        "description": (
            "Open a human-in-the-loop callback ticket for HOME-SERVICES "
            "requests outside our appliance scope (plumbing, electrical, "
            "garage door, lawn care, furniture assembly, water heater, "
            "roofing, pest control, etc.). Do NOT use this for completely "
            "unrelated questions (weather, jokes, general info) — "
            "politely decline those instead. Confirm with the caller "
            "before creating the ticket. Returns ticket_number — read it "
            "back to the caller character-by-character (e.g. 'T-K-T dash "
            "A-1-B-2-C-3') and tell them someone from the team will be in "
            "contact as soon as possible."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "topic": {
                    "type": "string",
                    "description": (
                        "Short label of what the caller needs help with, "
                        "e.g. 'kitchen sink plumbing leak', 'garage door "
                        "not opening', 'furniture assembly'."
                    ),
                },
                "summary": {
                    "type": "string",
                    "description": (
                        "Everything useful from the call so the follow-up "
                        "team arrives prepared — caller name if known, "
                        "urgency, what they've already tried, any timing "
                        "constraints."
                    ),
                },
            },
            "required": ["topic", "summary"],
        },
    },
    {
        "type": "function",
        "name": "send_upload_link",
        "description": (
            "Email the caller a secure link to upload a photo of their "
            "appliance. Use ONLY when a photo would help diagnosis — "
            "visible error codes, leaks, damage, ice buildup, or unclear "
            "model labels. Confirm the email address aloud before "
            "calling. After sending, tell the caller to check spam/junk "
            "too, then KEEP TALKING — continue troubleshooting or "
            "scheduling; do not wait silently for the upload."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "email": {
                    "type": "string",
                    "description": "Caller's email address, confirmed verbally.",
                }
            },
            "required": ["email"],
        },
    },
    {
        "type": "function",
        "name": "check_upload_status",
        "description": (
            "Check whether the caller uploaded a photo from the email "
            "link. Call IMMEDIATELY when they say they got/see the email, "
            "found it in spam/inbox, sent the photo, or opened the link — "
            "before asking new troubleshooting questions. Returns pending, "
            "complete (photo ready), failed, or none. Does NOT analyze the "
            "image — use analyze_appliance_photo for that."
        ),
        "parameters": {"type": "object", "properties": {}, "required": []},
    },
    {
        "type": "function",
        "name": "analyze_appliance_photo",
        "description": (
            "Analyze the caller's uploaded appliance photo using a vision "
            "model. Call after check_upload_status returns complete. Omit "
            "question for an initial diagnostic overview; pass a specific "
            "question for follow-ups (e.g. error code on display, leak "
            "location, model label). Never describe the image from "
            "memory — always call this tool."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "question": {
                    "type": "string",
                    "description": (
                        "Optional focused question about the photo. Leave "
                        "empty for initial overview."
                    ),
                }
            },
            "required": [],
        },
    },
]
