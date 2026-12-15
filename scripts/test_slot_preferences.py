"""Unit tests for preference-aware slot ranking (no database)."""

from __future__ import annotations

import inspect
from datetime import datetime, timedelta, timezone

from ai_agent.slot_preferences import (
    build_phrasing,
    parse_preferences,
    rank_slots_for_preferences,
)


def _slot(slot_id: int, tech_id: int, tech_name: str, start: datetime) -> dict:
    end = start + timedelta(hours=2)
    human = start.strftime("%a %b %-d, %H UTC")
    return {
        "slot_id": slot_id,
        "technician_id": tech_id,
        "tech_name": tech_name,
        "when_human": human,
        "start_at": start.isoformat(),
    }


def _tech(tech_id: int, name: str, slots: list[dict]) -> dict:
    return {"id": tech_id, "name": name, "slots": slots}


def test_tuesday_afternoon_prefers_tuesday_13utc() -> None:
    now = datetime(2026, 6, 12, 12, 0, tzinfo=timezone.utc)
    # Tomorrow Sat Jun 13 — earliest in naive sort
    sat_morning = datetime(2026, 6, 13, 9, 0, tzinfo=timezone.utc)
    sat_afternoon = datetime(2026, 6, 13, 13, 0, tzinfo=timezone.utc)
    # Tuesday Jun 16 afternoon (seed window)
    tue_afternoon = datetime(2026, 6, 16, 13, 0, tzinfo=timezone.utc)
    tue_evening = datetime(2026, 6, 16, 17, 0, tzinfo=timezone.utc)

    techs = [
        _tech(
            1,
            "Mark Lopez",
            [
                _slot(1, 1, "Mark Lopez", sat_morning),
                _slot(2, 1, "Mark Lopez", sat_afternoon),
                _slot(3, 1, "Mark Lopez", tue_afternoon),
                _slot(4, 1, "Mark Lopez", tue_evening),
            ],
        ),
        _tech(
            2,
            "James Williams",
            [
                _slot(5, 2, "James Williams", sat_morning),
                _slot(6, 2, "James Williams", tue_afternoon),
            ],
        ),
    ]

    options, partial = rank_slots_for_preferences(
        techs, "Tuesday afternoon", "60614", now=now, limit=2
    )
    # Two certified techs share Tue 13:00 (slots 3 & 6). Caller picks a TIME, so
    # that time collapses to one deterministic pick (lowest tech id -> slot 3),
    # and the second option must be a DIFFERENT time (Tue 17:00 -> slot 4).
    assert options[0]["slot_id"] == 3
    assert options[1]["slot_id"] == 4
    assert options[0]["when_human"] != options[1]["when_human"]
    assert not partial


def test_options_are_distinct_times_not_techs() -> None:
    """Same time, two techs -> one option for that time, second is another time."""
    now = datetime(2026, 6, 12, 12, 0, tzinfo=timezone.utc)
    tue_pm = datetime(2026, 6, 16, 13, 0, tzinfo=timezone.utc)
    wed_pm = datetime(2026, 6, 17, 13, 0, tzinfo=timezone.utc)
    techs = [
        _tech(1, "Mark Lopez", [_slot(1, 1, "Mark Lopez", tue_pm)]),
        _tech(2, "James Williams", [_slot(2, 2, "James Williams", tue_pm)]),
        _tech(3, "Sarah Chen", [_slot(3, 3, "Sarah Chen", wed_pm)]),
    ]
    options, _ = rank_slots_for_preferences(
        techs, "afternoon", "60614", now=now, limit=2
    )
    assert len(options) == 2
    assert {o["when_human"] for o in options} == {
        options[0]["when_human"],
        options[1]["when_human"],
    }
    assert options[0]["when_human"] != options[1]["when_human"]


def test_three_slot_cap_would_miss_tuesday() -> None:
    """Document why find_technicians must load the full window."""
    now = datetime(2026, 6, 12, 12, 0, tzinfo=timezone.utc)
    slots = []
    base = datetime(2026, 6, 13, 9, 0, tzinfo=timezone.utc)
    for i in range(3):
        slots.append(_slot(i + 1, 1, "Mark Lopez", base + timedelta(hours=4 * i)))
    tue = datetime(2026, 6, 16, 13, 0, tzinfo=timezone.utc)
    slots.append(_slot(99, 1, "Mark Lopez", tue))

    capped = [_s for _s in slots[:3]]
    options_capped, _ = rank_slots_for_preferences(
        [_tech(1, "Mark Lopez", capped)],
        "Tuesday afternoon",
        "60614",
        now=now,
    )
    assert options_capped[0]["slot_id"] != 99

    options_full, _ = rank_slots_for_preferences(
        [_tech(1, "Mark Lopez", slots)],
        "Tuesday afternoon",
        "60614",
        now=now,
    )
    assert options_full[0]["slot_id"] == 99


def test_parse_tuesday_afternoon() -> None:
    prefs = parse_preferences("Tuesday afternoon")
    assert 1 in prefs.weekdays
    assert "afternoon" in prefs.time_bands


def test_build_phrasing_partial() -> None:
    opts = [
        {
            "when_human": "Fri Jun 13, 9-11am",
            "tech_name": "Mark Lopez",
            "slot_id": 1,
            "technician_id": 1,
        },
        {
            "when_human": "Fri Jun 13, 1-3pm",
            "tech_name": "Sarah Chen",
            "slot_id": 2,
            "technician_id": 2,
        },
    ]
    text = build_phrasing(opts, "Tuesday afternoon", partial_match=True)
    assert "exact match" in text.lower()
    # Caller picks a time, not a person — phrasing must never name a technician.
    assert "Mark Lopez" not in text
    assert "Sarah Chen" not in text
    assert "9-11am" in text
    assert "1-3pm" in text


def test_build_phrasing_single_option_no_name() -> None:
    opts = [
        {
            "when_human": "Tue Jun 16, 1-3pm",
            "tech_name": "Maria Rodriguez",
            "slot_id": 1,
            "technician_id": 4,
        }
    ]
    text = build_phrasing(opts, "Tuesday afternoon")
    assert "Tue Jun 16, 1-3pm" in text
    assert "Maria Rodriguez" not in text


def test_parse_preferences_any_has_no_constraints() -> None:
    for raw in ("any", "any time", "no preference", "doesn't matter"):
        prefs = parse_preferences(raw)
        assert not prefs.has_constraints


def test_parse_asap_and_tomorrow() -> None:
    prefs = parse_preferences("ASAP tomorrow morning")
    assert prefs.asap
    assert prefs.tomorrow
    assert "morning" in prefs.time_bands


def test_rank_empty_inventory() -> None:
    options, partial = rank_slots_for_preferences([], "any", "60614")
    assert options == []
    assert partial is False


def test_rank_single_slot_returns_one_option() -> None:
    now = datetime(2026, 6, 12, 12, 0, tzinfo=timezone.utc)
    start = datetime(2026, 6, 16, 13, 0, tzinfo=timezone.utc)
    techs = [_tech(1, "Mark Lopez", [_slot(1, 1, "Mark Lopez", start)])]
    options, partial = rank_slots_for_preferences(
        techs, "any", "60614", now=now, limit=2
    )
    assert len(options) == 1
    assert options[0]["slot_id"] == 1
    assert partial is False


def test_same_time_picks_lowest_technician_id() -> None:
    now = datetime(2026, 6, 12, 12, 0, tzinfo=timezone.utc)
    start = datetime(2026, 6, 16, 13, 0, tzinfo=timezone.utc)
    techs = [
        _tech(5, "James Williams", [_slot(20, 5, "James Williams", start)]),
        _tech(2, "Mark Lopez", [_slot(10, 2, "Mark Lopez", start)]),
    ]
    options, _ = rank_slots_for_preferences(
        techs, "Tuesday afternoon", "60614", now=now, limit=1
    )
    assert len(options) == 1
    assert options[0]["technician_id"] == 2
    assert options[0]["slot_id"] == 10


def test_partial_match_when_morning_unavailable() -> None:
    now = datetime(2026, 6, 12, 12, 0, tzinfo=timezone.utc)
    afternoon = datetime(2026, 6, 13, 13, 0, tzinfo=timezone.utc)
    techs = [_tech(1, "Mark Lopez", [_slot(1, 1, "Mark Lopez", afternoon)])]
    options, partial = rank_slots_for_preferences(
        techs, "morning", "60614", now=now, limit=2
    )
    assert len(options) == 1
    assert partial is True


def test_asap_returns_two_earliest_distinct_times() -> None:
    now = datetime(2026, 6, 12, 12, 0, tzinfo=timezone.utc)
    early = datetime(2026, 6, 13, 9, 0, tzinfo=timezone.utc)
    mid = datetime(2026, 6, 13, 13, 0, tzinfo=timezone.utc)
    late = datetime(2026, 6, 13, 17, 0, tzinfo=timezone.utc)
    techs = [
        _tech(
            1,
            "Mark Lopez",
            [
                _slot(3, 1, "Mark Lopez", late),
                _slot(1, 1, "Mark Lopez", early),
                _slot(2, 1, "Mark Lopez", mid),
            ],
        )
    ]
    options, _ = rank_slots_for_preferences(techs, "ASAP", "60614", now=now, limit=2)
    assert [o["slot_id"] for o in options] == [1, 2]
    assert options[0]["when_human"] != options[1]["when_human"]


def test_build_phrasing_two_options_no_partial() -> None:
    opts = [
        {"when_human": "Mon Jun 15, 9-11am", "tech_name": "A"},
        {"when_human": "Tue Jun 16, 1-3pm", "tech_name": "B"},
    ]
    text = build_phrasing(opts, "any")
    assert "exact match" not in text.lower()
    assert "Which works better?" in text
    assert "A" not in text and "B" not in text
    assert "Mon Jun 15, 9-11am" in text
    assert "Tue Jun 16, 1-3pm" in text


def test_build_phrasing_empty_options() -> None:
    assert "don't see any open appointments" in build_phrasing([], "any").lower()


def test_build_phrasing_partial_not_added_for_any_preference() -> None:
    opts = [
        {"when_human": "Fri Jun 13, 9-11am", "tech_name": "Mark Lopez"},
        {"when_human": "Fri Jun 13, 1-3pm", "tech_name": "Sarah Chen"},
    ]
    text = build_phrasing(opts, "any", partial_match=True)
    assert "exact match" not in text.lower()


def test_flatten_uses_next_slots_key() -> None:
    now = datetime(2026, 6, 12, 12, 0, tzinfo=timezone.utc)
    start = datetime(2026, 6, 16, 13, 0, tzinfo=timezone.utc)
    slot = _slot(42, 7, "Robert Singh", start)
    techs = [{"id": 7, "name": "Robert Singh", "next_slots": [slot], "slots": []}]
    options, _ = rank_slots_for_preferences(techs, "any", "60614", now=now, limit=1)
    assert len(options) == 1
    assert options[0]["slot_id"] == 42
    assert options[0]["technician_id"] == 7


def _run_all() -> None:
    import sys

    mod = sys.modules[__name__]
    tests = [
        (name, fn)
        for name, fn in inspect.getmembers(mod, inspect.isfunction)
        if name.startswith("test_")
    ]
    failures: list[str] = []
    for name, fn in sorted(tests):
        try:
            fn()
        except Exception as exc:  # noqa: BLE001
            failures.append(f"{name}: {exc}")
    if failures:
        for line in failures:
            print(f"FAIL  {line}")
        raise SystemExit(1)
    print(f"All {len(tests)} slot_preferences tests passed.")


if __name__ == "__main__":
    _run_all()
