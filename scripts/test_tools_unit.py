"""Unit tests for tool helpers (no database)."""

from __future__ import annotations

import inspect
import re
from datetime import datetime, timezone

from ai_agent import tools
from ai_agent.tools import (
    _gen_conf_code,
    _gen_ticket_number,
    _human_time,
    get_troubleshooting_tips,
)


def test_human_time_formats_window() -> None:
    start = datetime(2026, 6, 16, 13, 0, tzinfo=timezone.utc)
    end = datetime(2026, 6, 16, 15, 0, tzinfo=timezone.utc)
    text = _human_time(start, end)
    assert "Jun 16" in text
    assert "1pm" in text.lower() or "1PM" in text or "1pm" in text
    assert "3pm" in text.lower() or "3PM" in text or "3pm" in text


def test_conf_code_format() -> None:
    code = _gen_conf_code()
    assert code.startswith("VOP-")
    assert len(code) == len("VOP-") + 6
    assert re.fullmatch(r"VOP-[A-HJ-NP-Z2-9]{6}", code)


def test_ticket_number_format() -> None:
    ticket = _gen_ticket_number()
    assert ticket.startswith("TKT-")
    assert re.fullmatch(r"TKT-[A-HJ-NP-Z2-9]{6}", ticket)


def test_troubleshooting_tips_exact_match() -> None:
    tips = get_troubleshooting_tips("refrigerator", "my fridge is not cooling")
    assert tips["steps"]
    assert any("temperature dial" in step.lower() for step in tips["steps"])


def test_troubleshooting_tips_default_fallback() -> None:
    tips = get_troubleshooting_tips("oven", "makes a weird humming noise")
    assert tips["steps"] == tools._DEFAULT_TIPS["steps"]


def test_troubleshooting_tips_case_insensitive_appliance() -> None:
    tips = get_troubleshooting_tips("Dryer", "no heat when running")
    assert any("lint" in step.lower() for step in tips["steps"])


def test_upload_link_base_url_adds_https() -> None:
    with tools.settings.model_copy(
        update={"email_upload_base_url": "example.ngrok.app"}
    ):
        url = tools._upload_link_base_url()
    assert url == "https://example.ngrok.app"


def test_upload_link_base_url_none_when_unset() -> None:
    import os

    with tools.settings.model_copy(
        update={"email_upload_base_url": "", "public_base_url": ""}
    ):
        old_email = os.environ.pop("EMAIL_UPLOAD_BASE_URL", None)
        old_public = os.environ.pop("PUBLIC_BASE_URL", None)
        try:
            assert tools._upload_link_base_url() is None
        finally:
            if old_email is not None:
                os.environ["EMAIL_UPLOAD_BASE_URL"] = old_email
            if old_public is not None:
                os.environ["PUBLIC_BASE_URL"] = old_public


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
    print(f"All {len(tests)} tools unit tests passed.")


if __name__ == "__main__":
    _run_all()
