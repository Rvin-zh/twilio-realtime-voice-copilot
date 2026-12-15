"""Unit tests for appointment proposer helpers (no database, no Gemini API)."""

from __future__ import annotations

import inspect
import json
import os
from unittest.mock import patch

from ai_agent import proposer
from ai_agent.proposer import _parse_response, propose_appointment_options


class _FakeResponse:
    def __init__(self, *, parsed: dict | None = None, text: str | None = None) -> None:
        self.parsed = parsed
        self.text = text


def test_parse_response_uses_parsed_attribute() -> None:
    payload = _parse_response(_FakeResponse(parsed={"phrasing": "Tuesday at 1pm."}))
    assert payload == {"phrasing": "Tuesday at 1pm."}


def test_parse_response_parses_json_text() -> None:
    payload = _parse_response(
        _FakeResponse(text=json.dumps({"phrasing": "Wednesday at 9am."}))
    )
    assert payload == {"phrasing": "Wednesday at 9am."}


def test_parse_response_strips_markdown_fence() -> None:
    payload = _parse_response(
        _FakeResponse(text='```json\n{"phrasing": "Thursday at 5pm."}\n```')
    )
    assert payload == {"phrasing": "Thursday at 5pm."}


def test_parse_response_invalid_json_returns_none() -> None:
    assert _parse_response(_FakeResponse(text="not json")) is None


def test_propose_no_technicians() -> None:
    with patch.object(proposer, "find_technicians", return_value={"technicians": []}):
        result = propose_appointment_options("60614", "refrigerator", "any")
    assert result["options"] == []
    assert "don't have any technicians" in result["phrasing"].lower()


def test_propose_no_open_slots() -> None:
    techs = [{"id": 1, "name": "Mark Lopez", "slots": [], "next_slots": []}]
    with patch.object(
        proposer, "find_technicians", return_value={"technicians": techs}
    ):
        result = propose_appointment_options("60614", "refrigerator", "any")
    assert result["options"] == []
    assert "don't see any open appointments" in result["phrasing"].lower()


def test_propose_python_phrasing_only() -> None:
    techs = [
        {
            "id": 4,
            "name": "Maria Rodriguez",
            "slots": [
                {
                    "slot_id": 137,
                    "technician_id": 4,
                    "tech_name": "Maria Rodriguez",
                    "when_human": "Tue Jun 16, 1pm-3pm",
                    "start_at": "2026-06-16T13:00:00+00:00",
                },
                {
                    "slot_id": 158,
                    "technician_id": 4,
                    "tech_name": "Maria Rodriguez",
                    "when_human": "Tue Jun 23, 1pm-3pm",
                    "start_at": "2026-06-23T13:00:00+00:00",
                },
            ],
        }
    ]
    with patch.object(
        proposer, "find_technicians", return_value={"technicians": techs}
    ):
        with patch.dict(os.environ, {"PROPOSER_USE_GEMINI": "false"}, clear=False):
            result = propose_appointment_options(
                "60614", "refrigerator", "Tuesday afternoon"
            )
    assert len(result["options"]) == 2
    assert "Maria Rodriguez" not in result["phrasing"]
    assert "Tue Jun 16, 1pm-3pm" in result["phrasing"]
    assert "Tue Jun 23, 1pm-3pm" in result["phrasing"]
    assert all("slot_id" in o and "technician_id" in o for o in result["options"])


def test_phrasing_instruction_forbids_technician_names() -> None:
    instruction = proposer._PHRASING_INSTRUCTION.lower()
    assert "do not mention any technician" in instruction
    assert "choosing a time only" in instruction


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
    print(f"All {len(tests)} proposer unit tests passed.")


if __name__ == "__main__":
    _run_all()
