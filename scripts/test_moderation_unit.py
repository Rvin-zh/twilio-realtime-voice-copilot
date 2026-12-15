"""Unit tests for parallel caller moderation (mocked OpenAI API)."""

from __future__ import annotations

import asyncio
import inspect
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from ai_agent.moderation import HANGUP_CATEGORIES, screen_caller_message


def _categories(**flags: bool) -> SimpleNamespace:
    return SimpleNamespace(**flags)


def _result(*, flagged: bool, categories: SimpleNamespace) -> SimpleNamespace:
    return SimpleNamespace(flagged=flagged, categories=categories)


def _mock_moderation_response(*results: SimpleNamespace) -> AsyncMock:
    client = AsyncMock()
    client.moderations.create = AsyncMock(
        return_value=SimpleNamespace(results=list(results))
    )
    return client


def test_empty_message_not_flagged() -> None:
    flagged, cat = asyncio.run(screen_caller_message("   "))
    assert flagged is False
    assert cat is None


def test_sexual_category_triggers_hangup() -> None:
    client = _mock_moderation_response(
        _result(flagged=True, categories=_categories(sexual=True))
    )
    with patch("ai_agent.moderation._get_client", return_value=client):
        flagged, cat = asyncio.run(screen_caller_message("explicit request"))
    assert flagged is True
    assert cat == "sexual"


def test_harassment_only_does_not_hang_up() -> None:
    client = _mock_moderation_response(
        _result(flagged=True, categories=_categories(harassment=True))
    )
    with patch("ai_agent.moderation._get_client", return_value=client):
        flagged, cat = asyncio.run(screen_caller_message("you are useless"))
    assert flagged is False
    assert cat is None


def test_api_failure_allows_message() -> None:
    client = AsyncMock()
    client.moderations.create = AsyncMock(side_effect=RuntimeError("network down"))
    with patch("ai_agent.moderation._get_client", return_value=client):
        flagged, cat = asyncio.run(screen_caller_message("hello"))
    assert flagged is False
    assert cat is None


def test_hangup_categories_include_self_harm_and_illicit() -> None:
    assert "self-harm" in HANGUP_CATEGORIES
    assert "illicit" in HANGUP_CATEGORIES
    assert "violence" not in HANGUP_CATEGORIES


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
    print(f"All {len(tests)} moderation unit tests passed.")


if __name__ == "__main__":
    _run_all()
