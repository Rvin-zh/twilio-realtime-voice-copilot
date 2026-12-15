"""Tool-layer verification harness.

Runs the tier-2 tools against the seeded Postgres DB and prints pass/fail
for each scenario. Exits non-zero on any failure.

Usage:
    .venv/bin/python -m scripts.test_tools
"""

from __future__ import annotations

import sys
import traceback
from pprint import pformat

from dotenv import load_dotenv

load_dotenv(".env")

from ai_agent.tools import (  # noqa: E402  (env vars must be loaded first)
    analyze_appliance_photo,
    book_appointment,
    check_upload_status,
    find_technicians,
    get_troubleshooting_tips,
    list_available_slots,
    lookup_appointment_by_phone,
    send_upload_link,
)
from app.db import engine, init_db, session  # noqa: E402
from app.models import Appointment, AvailabilitySlot, Call, ImageUpload  # noqa: E402
from sqlalchemy import delete  # noqa: E402
from sqlalchemy.orm import Session  # noqa: E402
from unittest.mock import patch  # noqa: E402


CALLER = "+15551234567"
TEST_STREAM_SID = "MZTEST1234567890tier3"
TEST_EMAIL = "test@example.com"


def reset_appointments_and_unbook_slots() -> None:
    """Wipe appointments + un-book all slots so the test is repeatable."""
    with Session(engine) as s:
        s.execute(delete(ImageUpload))
        s.execute(delete(Appointment))
        s.execute(AvailabilitySlot.__table__.update().values(booked=False))
        s.commit()


def ensure_test_call() -> None:
    with session() as s:
        existing = (
            s.query(Call)
            .filter(Call.twilio_stream_sid == TEST_STREAM_SID)
            .one_or_none()
        )
        if existing is None:
            s.add(
                Call(
                    twilio_stream_sid=TEST_STREAM_SID,
                    caller_phone=CALLER,
                )
            )


def section(title: str) -> None:
    print(f"\n=== {title} ===")


def assert_ok(condition: bool, msg: str) -> None:
    if condition:
        print(f"  PASS  {msg}")
    else:
        print(f"  FAIL  {msg}")
        global FAILED
        FAILED += 1


FAILED = 0


def main() -> int:
    global FAILED
    init_db()  # idempotent
    reset_appointments_and_unbook_slots()

    # ---- 1. find_technicians: known zip + appliance has results ----
    section("1. find_technicians('60614', 'refrigerator')")
    r = find_technicians("60614", "refrigerator")
    print(pformat(r))
    assert_ok(len(r["technicians"]) >= 1, "returns >= 1 tech")
    tech_id = r["technicians"][0]["id"]
    tech_name = r["technicians"][0]["name"]

    # ---- 2. find_technicians: unknown zip ----
    section("2. find_technicians('99999', 'refrigerator')")
    r = find_technicians("99999", "refrigerator")
    print(pformat(r))
    assert_ok(r["technicians"] == [], "returns empty list for unknown zip")

    # ---- 3. find_technicians: zip exists but no specialty match ----
    section("3. find_technicians('60614', 'spaceship')")
    r = find_technicians("60614", "spaceship")
    print(pformat(r))
    assert_ok(r["technicians"] == [], "returns empty for nonsense appliance")

    # ---- 4. list_available_slots: tech has future slots ----
    section(f"4. list_available_slots({tech_id})")
    r = list_available_slots(tech_id)
    print(pformat(r))
    assert_ok(len(r["slots"]) >= 3, "returns >= 3 future slots")
    slot_id = r["slots"][0]["slot_id"]

    # ---- 5. book_appointment: first booking succeeds ----
    section(f"5. book_appointment(slot={slot_id}, tech={tech_id}) — first try")
    r = book_appointment(
        slot_id=slot_id,
        technician_id=tech_id,
        customer_name="Test Customer",
        appliance="refrigerator",
        symptom_summary="Not cooling at all since this morning",
        zip_code="60614",
        details="Caller reports warm fridge section; no prior repairs.",
        caller_phone=CALLER,
    )
    print(pformat(r))
    assert_ok(r.get("ok") is True, "first booking returns ok=True")
    assert_ok(
        bool(r.get("confirmation_code", "").startswith("VOP-")),
        "confirmation code has VOP- prefix",
    )

    # ---- 6. book_appointment: same slot, second try -> slot_taken ----
    section(f"6. book_appointment(slot={slot_id}) — second try, should fail")
    r2 = book_appointment(
        slot_id=slot_id,
        technician_id=tech_id,
        customer_name="Another Customer",
        appliance="refrigerator",
        symptom_summary="Different complaint",
        zip_code="60614",
        details="Second caller; slot should already be taken.",
        caller_phone="+15559999999",
    )
    print(pformat(r2))
    assert_ok(r2.get("ok") is False, "second booking returns ok=False")
    assert_ok(r2.get("error") == "slot_taken", "error code is 'slot_taken'")

    # ---- 7. lookup_appointment_by_phone: caller sees their booking ----
    section(f"7. lookup_appointment_by_phone(caller={CALLER})")
    r = lookup_appointment_by_phone(caller_phone=CALLER)
    print(pformat(r))
    assert_ok(len(r["appointments"]) == 1, "exactly 1 appointment for caller")
    assert_ok(
        r["appointments"][0]["tech_name"] == tech_name,
        f"appointment is with {tech_name}",
    )

    # ---- 8. get_troubleshooting_tips: refrigerator + not cooling ----
    section("8. get_troubleshooting_tips('refrigerator', 'not cooling at all')")
    r = get_troubleshooting_tips("refrigerator", "not cooling at all")
    print(pformat(r))
    assert_ok(2 <= len(r["steps"]) <= 4, "returns 2-3 steps")

    # ---- 9. Tier 3: send_upload_link + check_upload_status ----
    section("9. send_upload_link (mocked email)")
    ensure_test_call()
    with patch("ai_agent.tools.send_upload_link_email") as mock_send:
        with patch("ai_agent.tools.settings") as mock_settings:
            mock_settings.email_upload_base_url = "https://test.ngrok.app"
            mock_settings.public_base_url = ""
            mock_settings.resend_api_key = "re_test"
            r = send_upload_link(TEST_EMAIL, stream_sid=TEST_STREAM_SID)
    print(pformat(r))
    assert_ok(r.get("ok") is True, "send_upload_link returns ok=True")
    assert_ok(r.get("status") == "pending", "status is pending")
    assert_ok(mock_send.called, "Resend email was invoked")

    section("10. check_upload_status — pending")
    r = check_upload_status(stream_sid=TEST_STREAM_SID)
    print(pformat(r))
    assert_ok(r.get("status") == "pending", "upload still pending")

    section("11. check_upload_status — complete (photo saved, not analyzed)")
    with session() as s:
        upload = (
            s.query(ImageUpload)
            .filter(ImageUpload.email == TEST_EMAIL)
            .order_by(ImageUpload.created_at.desc())
            .first()
        )
        upload.status = "complete"
        upload.image_path = "/tmp/test-appliance.jpg"
        upload.analysis_text = None
    r = check_upload_status(stream_sid=TEST_STREAM_SID)
    print(pformat(r))
    assert_ok(r.get("status") == "complete", "upload is complete")
    assert_ok("analysis" not in r, "check_upload_status does not return analysis")

    section("12. analyze_appliance_photo (mocked vision)")
    mock_analysis = "Looks like a washer with a leaking hose."
    with patch("ai_agent.tools.analyze_appliance_image", return_value=mock_analysis):
        with patch("pathlib.Path.is_file", return_value=True):
            with patch("pathlib.Path.read_bytes", return_value=b"fake-image"):
                r = analyze_appliance_photo(stream_sid=TEST_STREAM_SID)
    print(pformat(r))
    assert_ok(r.get("ok") is True, "analyze_appliance_photo returns ok=True")
    assert_ok("washer" in r.get("analysis", "").lower(), "analysis returned")

    section("13. check_upload_status — none (unknown stream)")
    r = check_upload_status(stream_sid="MZunknown")
    print(pformat(r))
    assert_ok(r.get("status") == "none", "no upload for unknown call")

    print(f"\n--- SUMMARY: {FAILED} failure(s) ---")
    return 0 if FAILED == 0 else 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:
        traceback.print_exc()
        sys.exit(2)
