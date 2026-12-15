"""Unit tests for OpenAI Realtime session constants and phantom filters."""

from __future__ import annotations

import inspect

from ai_agent import openai_realtime as ort


def test_phantom_farewell_matches_short_goodbyes() -> None:
    for text in ("Bye.", "thanks!", "Thank you", "OK", "goodbye"):
        assert ort._PHANTOM_FAREWELL_RE.match(text), f"expected phantom: {text!r}"


def test_phantom_farewell_does_not_match_real_speech() -> None:
    for text in (
        "Tuesday afternoon works for me.",
        "Marina Rodriguez is good.",
        "Can I get a technician?",
        "My refrigerator is not cooling.",
    ):
        assert not ort._PHANTOM_FAREWELL_RE.match(text), f"unexpected phantom: {text!r}"


def test_turn_detection_eagerness_is_medium() -> None:
    assert ort.TURN_DETECTION["eagerness"] == "medium"
    assert ort.TURN_DETECTION["type"] == "semantic_vad"


def test_summary_batch_constants() -> None:
    assert ort.MIN_USER_MESSAGES_FOR_SUMMARY == 5
    assert ort.USER_MESSAGES_PER_SUMMARY_BATCH == 5


def test_echo_gate_constants_in_expected_range() -> None:
    assert 0.3 <= ort.ECHO_GATE_TAIL_S <= 0.6
    assert 0.5 <= ort.POST_AGENT_INPUT_MUTE_S <= 1.5
    assert 0.5 <= ort.KICKOFF_GUARD_S <= 2.0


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
    print(f"All {len(tests)} realtime unit tests passed.")


if __name__ == "__main__":
    _run_all()
