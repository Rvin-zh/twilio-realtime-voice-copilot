"""Unit tests for voice-agent prompt assembly."""

from __future__ import annotations

import inspect

from ai_agent.prompt import build_system_instruction


def test_build_system_instruction_without_prior_summary() -> None:
    text = build_system_instruction(None)
    assert "CONTEXT FROM EARLIER IN THIS CALL" not in text
    assert "VoiceOps Support" in text
    assert "propose_appointment_options" in text


def test_build_system_instruction_with_prior_summary() -> None:
    text = build_system_instruction("Caller zip 60614, refrigerator not cooling.")
    assert "CONTEXT FROM EARLIER IN THIS CALL" in text
    assert "60614" in text
    assert "do NOT re-ask" in text.lower() or "do not re-ask" in text.lower()


def test_prompt_time_first_booking_rules() -> None:
    text = build_system_instruction(None)
    lowered = text.lower()
    assert "choosing a time" in lowered or "time only" in lowered
    assert "technician is assigned automatically" in lowered


def test_prompt_requires_filler_before_proposer() -> None:
    text = build_system_instruction(None)
    assert (
        "filler line is required" in text.lower() or "filler line is REQUIRED" in text
    )


def test_prompt_no_end_call_tool() -> None:
    text = build_system_instruction(None)
    assert "do not have a tool to hang up" in text.lower()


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
    print(f"All {len(tests)} prompt unit tests passed.")


if __name__ == "__main__":
    _run_all()
