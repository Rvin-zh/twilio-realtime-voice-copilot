"""Unit tests for call summarizer helpers (no database, no Gemini API)."""

from __future__ import annotations

import inspect
import json

from ai_agent.summarizer import CallSummarizer, _render_transcript


class _FakeResponse:
    def __init__(self, *, parsed: dict | None = None, text: str | None = None) -> None:
        self.parsed = parsed
        self.text = text


def test_render_transcript_formats_roles() -> None:
    turns = [
        {"role": "user", "text": "My washer won't drain."},
        {"role": "assistant", "text": "What's your zip code?"},
    ]
    rendered = _render_transcript(turns)
    assert "Caller: My washer won't drain." in rendered
    assert "Agent: What's your zip code?" in rendered


def test_render_transcript_skips_empty_lines() -> None:
    turns = [
        {"role": "user", "text": "  "},
        {"role": "assistant", "text": "Got it."},
    ]
    rendered = _render_transcript(turns)
    assert rendered == "Agent: Got it."


def test_parse_response_json_text() -> None:
    payload = CallSummarizer._parse_response(
        _FakeResponse(text=json.dumps({"summary": "Zip 60614.", "key_facts": {}}))
    )
    assert payload is not None
    assert payload["summary"] == "Zip 60614."


def test_parse_response_invalid_json_returns_none() -> None:
    assert CallSummarizer._parse_response(_FakeResponse(text="not-json")) is None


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
    print(f"All {len(tests)} summarizer unit tests passed.")


if __name__ == "__main__":
    _run_all()
