"""Preference-aware slot ranking for the appointment proposer.

Slots in the DB use UTC timestamps (seed: 09:00 / 13:00 / 17:00 UTC windows).
Day names are interpreted in the caller's local timezone (from zip). Time-of-day
bands match the seeded UTC windows: morning=9, afternoon=13, evening=17.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

# Demo zips from seed.py → IANA timezone for local weekday matching.
_ZIP_TIMEZONE: dict[str, str] = {
    "60614": "America/Chicago",
    "60601": "America/Chicago",
    "60615": "America/Chicago",
    "90001": "America/Los_Angeles",
    "90002": "America/Los_Angeles",
    "10001": "America/New_York",
    "10002": "America/New_York",
    "10003": "America/New_York",
    "30301": "America/New_York",
    "30302": "America/New_York",
}

_DEFAULT_TZ = "America/Chicago"

# Seeded slot start hours (UTC) — see app/seed.py _SLOT_HOURS_OF_DAY.
_MORNING_UTC = 9
_AFTERNOON_UTC = 13
_EVENING_UTC = 17

_DAY_NAMES: dict[str, int] = {
    "monday": 0,
    "mon": 0,
    "tuesday": 1,
    "tue": 1,
    "tues": 1,
    "wednesday": 2,
    "wed": 2,
    "thursday": 3,
    "thu": 3,
    "thur": 3,
    "thurs": 3,
    "friday": 4,
    "fri": 4,
    "saturday": 5,
    "sat": 5,
    "sunday": 6,
    "sun": 6,
}


@dataclass
class ParsedPreferences:
    """Structured view of free-text caller preferences."""

    raw: str = "any"
    weekdays: set[int] = field(default_factory=set)
    time_bands: set[str] = field(default_factory=set)  # morning | afternoon | evening
    asap: bool = False
    tomorrow: bool = False
    today: bool = False
    weekend_only: bool = False
    weekday_only: bool = False
    after_5pm: bool = False

    @property
    def has_constraints(self) -> bool:
        return bool(
            self.weekdays
            or self.time_bands
            or self.asap
            or self.tomorrow
            or self.today
            or self.weekend_only
            or self.weekday_only
            or self.after_5pm
        )


def parse_preferences(text: str | None) -> ParsedPreferences:
    """Parse free-text preferences from the voice agent."""
    raw = (text or "").strip() or "any"
    lower = raw.lower()
    if lower in {"any", "any time", "anytime", "no preference", "doesn't matter"}:
        return ParsedPreferences(raw=raw)

    prefs = ParsedPreferences(raw=raw)

    for token, dow in _DAY_NAMES.items():
        if re.search(rf"\b{re.escape(token)}\b", lower):
            prefs.weekdays.add(dow)

    if re.search(r"\b(morning|mornings|am)\b", lower):
        prefs.time_bands.add("morning")
    if re.search(r"\b(afternoon|afternoons)\b", lower):
        prefs.time_bands.add("afternoon")
    if re.search(r"\b(evening|evenings|pm)\b", lower) and not re.search(
        r"\bafter\s*5", lower
    ):
        prefs.time_bands.add("evening")
    if re.search(r"\b(asap|as soon as possible|soonest|earliest)\b", lower):
        prefs.asap = True
    if re.search(r"\btomorrow\b", lower):
        prefs.tomorrow = True
    if re.search(r"\btoday\b", lower):
        prefs.today = True
    if re.search(r"\b(weekend|weekends|saturday|sunday|sat|sun)\b", lower):
        prefs.weekend_only = True
    if re.search(r"\b(weekday|weekdays|week day)\b", lower):
        prefs.weekday_only = True
    if re.search(r"\bafter\s*5\b", lower):
        prefs.after_5pm = True
        prefs.time_bands.add("evening")

    return prefs


def _local_start(start_at: datetime, zip_code: str) -> datetime:
    tz = ZoneInfo(_ZIP_TIMEZONE.get(zip_code, _DEFAULT_TZ))
    if start_at.tzinfo is None:
        start_at = start_at.replace(tzinfo=timezone.utc)
    return start_at.astimezone(tz)


def _utc_hour(start_at: datetime) -> int:
    if start_at.tzinfo is None:
        start_at = start_at.replace(tzinfo=timezone.utc)
    return start_at.astimezone(timezone.utc).hour


def _time_band_for_utc_hour(hour: int) -> str:
    if hour == _MORNING_UTC:
        return "morning"
    if hour == _AFTERNOON_UTC:
        return "afternoon"
    if hour == _EVENING_UTC:
        return "evening"
    return "other"


def _score_slot(
    start_at: datetime,
    prefs: ParsedPreferences,
    zip_code: str,
    now: datetime,
) -> tuple[int, datetime]:
    """Higher score = better match. Tie-break: earlier start_at."""
    if start_at.tzinfo is None:
        start_at = start_at.replace(tzinfo=timezone.utc)
    local = _local_start(start_at, zip_code)
    score = 0
    utc_hour = _utc_hour(start_at)
    band = _time_band_for_utc_hour(utc_hour)

    if prefs.weekdays:
        if local.weekday() in prefs.weekdays:
            score += 100
        else:
            score -= 500

    if prefs.time_bands:
        if band in prefs.time_bands:
            score += 80
        elif band != "other":
            score -= 40

    if prefs.tomorrow:
        tomorrow = now.astimezone(local.tzinfo).date() + timedelta(days=1)
        if local.date() == tomorrow:
            score += 60
        else:
            score -= 30

    if prefs.today:
        today = now.astimezone(local.tzinfo).date()
        if local.date() == today:
            score += 60
        else:
            score -= 30

    if prefs.weekend_only:
        if local.weekday() >= 5:
            score += 50
        else:
            score -= 50

    if prefs.weekday_only:
        if local.weekday() < 5:
            score += 50
        else:
            score -= 50

    if prefs.after_5pm:
        if utc_hour >= _EVENING_UTC:
            score += 50
        else:
            score -= 30

    if prefs.asap or not prefs.has_constraints:
        # Prefer sooner appointments when ASAP or no constraints.
        score += max(0, 40 - int((start_at - now).total_seconds() // 3600))

    return score, start_at


def _flatten_slots(techs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    flat: list[dict[str, Any]] = []
    for tech in techs:
        tech_id = tech["id"]
        tech_name = tech["name"]
        for slot in tech.get("slots") or tech.get("next_slots") or []:
            flat.append(
                {
                    "slot_id": slot["slot_id"],
                    "technician_id": tech_id,
                    "tech_name": tech_name,
                    "when_human": slot.get("human") or slot.get("when_human"),
                    "start_at": slot["start_at"],
                }
            )
    return flat


def rank_slots_for_preferences(
    techs: list[dict[str, Any]],
    preferences: str | None,
    zip_code: str,
    *,
    limit: int = 2,
    now: datetime | None = None,
) -> tuple[list[dict[str, Any]], bool]:
    """Return up to `limit` best slots and whether match is partial.

    `partial_match` is True when constraints were given but the best slots
    did not fully satisfy them (negative day/band score on the picks).
    """
    now = now or datetime.now(timezone.utc)
    prefs = parse_preferences(preferences)
    flat = _flatten_slots(techs)
    if not flat:
        return [], False

    scored: list[tuple[int, datetime, dict[str, Any]]] = []
    for slot in flat:
        start_at = datetime.fromisoformat(slot["start_at"])
        score, start_at = _score_slot(start_at, prefs, zip_code, now)
        scored.append((score, start_at, slot))

    # technician_id tie-break makes same-time/different-tech picks deterministic
    # (lowest id wins) so the caller chooses a TIME, not a person.
    scored.sort(key=lambda row: (-row[0], row[1], row[2]["technician_id"]))

    # Offer up to `limit` slots with DISTINCT start times. When several certified
    # techs share the same time, the sort already collapsed them to one (lowest
    # technician_id); skipping seen times here drops the duplicates.
    picked: list[dict[str, Any]] = []
    used_times: set[datetime] = set()

    for _score, start_at, slot in scored:
        if len(picked) >= limit:
            break
        if start_at in used_times:
            continue
        picked.append(
            {
                "slot_id": slot["slot_id"],
                "technician_id": slot["technician_id"],
                "tech_name": slot["tech_name"],
                "when_human": slot["when_human"],
            }
        )
        used_times.add(start_at)

    best_score = scored[0][0] if scored else 0
    partial = False
    if prefs.has_constraints and picked:
        top_score = next(
            (s for s, _st, sl in scored if sl["slot_id"] == picked[0]["slot_id"]),
            best_score,
        )
        partial = top_score < 100

    return picked[:limit], partial


def build_phrasing(
    options: list[dict[str, Any]],
    preferences: str | None,
    *,
    partial_match: bool = False,
) -> str:
    """Natural spoken sentence for the voice agent.

    The caller chooses a TIME; the certified technician is assigned
    automatically, so phrasing names a time only — never a technician.
    """
    if not options:
        return "I don't see any open appointments right now."
    if len(options) == 1:
        return f"I have {options[0]['when_human']}. Does that work?"
    a, b = options[0], options[1]
    prefix = ""
    if partial_match and (preferences or "").strip().lower() not in {
        "",
        "any",
        "any time",
    }:
        prefix = "I don't have an exact match for that, but "
    return (
        f"{prefix}I can offer {a['when_human']}, "
        f"or {b['when_human']}. Which works better?"
    )
