"""Tools exposed to the Gemini Live model.

`caller_phone` is NEVER a model-visible argument. The Twilio session has the
verified `From` number — we inject it server-side in the tool dispatcher.

All functions are synchronous (SQL queries). They're invoked from the async
voice loop via `asyncio.to_thread`.
"""

from __future__ import annotations

import os
import secrets
import string
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import joinedload

from app.db import session
from app.config import settings
from app.email_service import send_upload_link_email
from app.vision import analyze_appliance_image
from app.models import (
    Appointment,
    AvailabilitySlot,
    CallbackTicket,
    Call,
    ImageUpload,
    ServiceArea,
    Specialty,
    Technician,
)


# ---------------------------------------------------------------------------
# Helpers


def _human_time(start: datetime, end: datetime) -> str:
    """'Tue Jun 10, 9-11am' — short and easy to say on a phone call."""
    day = start.strftime("%a %b %-d")

    def fmt(dt: datetime) -> str:
        hour = dt.hour % 12 or 12
        ampm = "am" if dt.hour < 12 else "pm"
        return f"{hour}{ampm}" if dt.minute == 0 else f"{hour}:{dt.minute:02d}{ampm}"

    return f"{day}, {fmt(start)}-{fmt(end)}"


def _gen_conf_code() -> str:
    """E.g. 'VOP-A1B2C3'. Avoid easily-confused chars on a phone (0/O, 1/I)."""
    alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
    return "VOP-" + "".join(secrets.choice(alphabet) for _ in range(6))


def _gen_ticket_number() -> str:
    """E.g. 'TKT-A1B2C3'. Same phone-safe alphabet as confirmation codes."""
    alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
    return "TKT-" + "".join(secrets.choice(alphabet) for _ in range(6))


# ---------------------------------------------------------------------------
# Tools


def find_technicians(
    zip_code: str,
    appliance: str,
    *,
    max_slots_per_tech: int | None = 3,
    days_ahead: int = 14,
) -> dict[str, Any]:
    """Find active technicians covering this zip + certified for this appliance.

    Returns each tech with upcoming slots inline. Default cap is 3 (legacy /
    quick peek). The proposer passes ``max_slots_per_tech=None`` to load the
    full window so preference matching can see Tuesday afternoon, etc.
    """
    with session() as s:
        stmt = (
            select(Technician)
            .join(ServiceArea, ServiceArea.technician_id == Technician.id)
            .join(Specialty, Specialty.technician_id == Technician.id)
            .where(Technician.employment_status == "ACTIVE")
            .where(ServiceArea.zip_code == zip_code)
            .where(Specialty.appliance == appliance)
            .options(joinedload(Technician.slots))
            .distinct()
        )
        techs = s.execute(stmt).unique().scalars().all()

        results = []
        now = datetime.now(timezone.utc)
        cutoff = now + timedelta(days=days_ahead)
        for t in techs:
            future_slots = sorted(
                (sl for sl in t.slots if not sl.booked and now < sl.start_at <= cutoff),
                key=lambda x: x.start_at,
            )
            if max_slots_per_tech is not None:
                future_slots = future_slots[:max_slots_per_tech]
            slot_payload = [
                {
                    "slot_id": sl.id,
                    "human": _human_time(sl.start_at, sl.end_at),
                    "start_at": sl.start_at.isoformat(),
                    "end_at": sl.end_at.isoformat(),
                }
                for sl in future_slots
            ]
            results.append(
                {
                    "id": t.id,
                    "name": t.name,
                    "next_slots": slot_payload,
                    "slots": slot_payload,
                }
            )

        if not results:
            return {
                "technicians": [],
                "message": (
                    f"No active technicians cover zip {zip_code} for {appliance}."
                ),
            }
        return {"technicians": results}


def list_available_slots(technician_id: int, days_ahead: int = 7) -> dict[str, Any]:
    """Available time windows for one technician over the next N days."""
    now = datetime.now(timezone.utc)
    cutoff = now + timedelta(days=days_ahead)
    with session() as s:
        stmt = (
            select(AvailabilitySlot)
            .where(AvailabilitySlot.technician_id == technician_id)
            .where(AvailabilitySlot.booked.is_(False))
            .where(AvailabilitySlot.start_at > now)
            .where(AvailabilitySlot.start_at <= cutoff)
            .order_by(AvailabilitySlot.start_at)
        )
        slots = s.execute(stmt).scalars().all()
        return {
            "slots": [
                {
                    "slot_id": sl.id,
                    "start_at": sl.start_at.isoformat(),
                    "end_at": sl.end_at.isoformat(),
                    "human": _human_time(sl.start_at, sl.end_at),
                }
                for sl in slots
            ]
        }


def book_appointment(
    slot_id: int,
    technician_id: int,
    customer_name: str,
    appliance: str,
    symptom_summary: str,
    zip_code: str,
    details: str,
    *,
    caller_phone: str,
) -> dict[str, Any]:
    """Book the given slot. Atomic: SELECT FOR UPDATE prevents double-booking.

    `zip_code` is the caller's 5-digit zip — same value the model passed to
    find_technicians. Stored on the appointment row for tech routing and
    later analytics.

    `details` is everything else the tech should know — brand, model number,
    what the caller already tried, error codes, parking / pets / gate code,
    prior repairs, anything that helps the tech arrive prepared. The model is
    instructed to always populate this from the call so far; we don't accept
    empty/None to keep the data useful.
    """
    with session() as s:
        slot = s.execute(
            select(AvailabilitySlot)
            .where(AvailabilitySlot.id == slot_id)
            .where(AvailabilitySlot.technician_id == technician_id)
            .with_for_update()
        ).scalar_one_or_none()

        if slot is None:
            return {
                "ok": False,
                "error": "unknown_slot",
                "message": "That slot doesn't exist for this technician.",
            }

        if slot.booked:
            return {
                "ok": False,
                "error": "slot_taken",
                "message": "That slot was just taken by someone else.",
            }

        tech = s.get(Technician, technician_id)
        if tech is None or tech.employment_status != "ACTIVE":
            return {
                "ok": False,
                "error": "unknown_technician",
                "message": "Technician not available.",
            }

        conf = _gen_conf_code()
        appt = Appointment(
            slot_id=slot.id,
            technician_id=tech.id,
            customer_phone=caller_phone or "unknown",
            customer_name=customer_name,
            zip_code=zip_code,
            appliance=appliance,
            symptom_summary=symptom_summary,
            details=details,
            confirmation_code=conf,
        )
        slot.booked = True
        s.add(appt)
        s.flush()

        return {
            "ok": True,
            "confirmation_code": conf,
            "tech_name": tech.name,
            # Tech's phone is intentionally exposed post-booking so the agent
            # can read it back. Never include in pre-booking discovery
            # (find_technicians) — that's privacy by default until commitment.
            "tech_phone": tech.phone,
            "when_human": _human_time(slot.start_at, slot.end_at),
            "appliance": appliance,
            "zip_code": zip_code,
            "details": details,
        }


def cancel_appointment(
    confirmation_code: str,
    *,
    caller_phone: str,
) -> dict[str, Any]:
    """Cancel an existing appointment.

    Marks Appointment.status='cancelled' and frees the AvailabilitySlot so a
    different caller can book it. Identity-checked: the appointment's
    customer_phone must match the verified caller_phone. Idempotent — calling
    twice on the same conf code returns already_cancelled the second time.
    """
    with session() as s:
        appt = s.execute(
            select(Appointment).where(
                Appointment.confirmation_code == confirmation_code
            )
        ).scalar_one_or_none()

        if appt is None:
            return {
                "ok": False,
                "error": "unknown_appointment",
                "message": "No appointment with that confirmation code.",
            }
        if appt.customer_phone != caller_phone:
            # Never reveal whether the conf code exists for someone else.
            return {
                "ok": False,
                "error": "unknown_appointment",
                "message": "No appointment with that confirmation code.",
            }
        if appt.status == "cancelled":
            return {
                "ok": True,
                "already_cancelled": True,
                "confirmation_code": confirmation_code,
            }

        slot = s.execute(
            select(AvailabilitySlot)
            .where(AvailabilitySlot.id == appt.slot_id)
            .with_for_update()
        ).scalar_one_or_none()
        if slot is not None:
            slot.booked = False
        appt.status = "cancelled"
        s.flush()

        return {
            "ok": True,
            "confirmation_code": confirmation_code,
            "message": "Cancelled.",
        }


def reschedule_appointment(
    confirmation_code: str,
    new_slot_id: int,
    new_technician_id: int,
    *,
    caller_phone: str,
) -> dict[str, Any]:
    """Move an existing appointment to a different slot.

    Atomic swap: free the old slot, claim the new one, update appointment.
    Confirmation code stays the same — the caller doesn't have to remember a
    new one. If the new slot was taken between offer and book, returns
    slot_taken without changing anything.
    """
    with session() as s:
        appt = s.execute(
            select(Appointment).where(
                Appointment.confirmation_code == confirmation_code
            )
        ).scalar_one_or_none()

        if appt is None or appt.customer_phone != caller_phone:
            return {
                "ok": False,
                "error": "unknown_appointment",
                "message": "No appointment with that confirmation code.",
            }
        if appt.status == "cancelled":
            return {
                "ok": False,
                "error": "cancelled",
                "message": "That appointment was cancelled. Book a new one instead.",
            }

        # Lock the NEW slot first to check availability under contention.
        new_slot = s.execute(
            select(AvailabilitySlot)
            .where(AvailabilitySlot.id == new_slot_id)
            .where(AvailabilitySlot.technician_id == new_technician_id)
            .with_for_update()
        ).scalar_one_or_none()
        if new_slot is None:
            return {
                "ok": False,
                "error": "unknown_slot",
                "message": "That slot doesn't exist for this technician.",
            }
        if new_slot.booked and new_slot.id != appt.slot_id:
            return {
                "ok": False,
                "error": "slot_taken",
                "message": "That slot was just taken by someone else.",
            }

        tech = s.get(Technician, new_technician_id)
        if tech is None or tech.employment_status != "ACTIVE":
            return {
                "ok": False,
                "error": "unknown_technician",
                "message": "Technician not available.",
            }

        # Free the old slot, claim the new one. Lock the old slot too.
        if new_slot.id != appt.slot_id:
            old_slot = s.execute(
                select(AvailabilitySlot)
                .where(AvailabilitySlot.id == appt.slot_id)
                .with_for_update()
            ).scalar_one_or_none()
            if old_slot is not None:
                old_slot.booked = False
            new_slot.booked = True
            appt.slot_id = new_slot.id
            appt.technician_id = tech.id
        s.flush()

        return {
            "ok": True,
            "confirmation_code": confirmation_code,
            "tech_name": tech.name,
            "tech_phone": tech.phone,
            "when_human": _human_time(new_slot.start_at, new_slot.end_at),
            "appliance": appt.appliance,
            "details": appt.details,
        }


def lookup_appointment_by_phone(*, caller_phone: str) -> dict[str, Any]:
    """Return SCHEDULED appointments for the caller. Cancelled ones are hidden.

    Cancelled rows are deliberately filtered out so the model doesn't read
    them back to the caller as if they were active.
    """
    with session() as s:
        stmt = (
            select(Appointment, AvailabilitySlot, Technician)
            .join(AvailabilitySlot, AvailabilitySlot.id == Appointment.slot_id)
            .join(Technician, Technician.id == Appointment.technician_id)
            .where(Appointment.customer_phone == caller_phone)
            .where(Appointment.status == "scheduled")
            .order_by(AvailabilitySlot.start_at.desc())
        )
        rows = s.execute(stmt).all()
        return {
            "appointments": [
                {
                    "confirmation_code": appt.confirmation_code,
                    "when_human": _human_time(slot.start_at, slot.end_at),
                    "tech_name": tech.name,
                    "tech_phone": tech.phone,
                    "technician_id": tech.id,
                    "slot_id": slot.id,
                    "appliance": appt.appliance,
                    "zip_code": appt.zip_code,
                    "details": appt.details,
                    "status": appt.status,
                }
                for appt, slot, tech in rows
            ]
        }


def create_callback_ticket(
    topic: str,
    summary: str,
    *,
    caller_phone: str,
) -> dict[str, Any]:
    """Create a human-in-the-loop callback ticket.

    Used when the caller asks for HOME-SERVICES help outside our appliance
    repair scope (plumbing, electrical, garage door, lawn care, furniture
    assembly, etc.). A human team-member picks it up async; the agent just
    reads the ticket number back so the caller has a reference.

    `topic` is a short label of what they need. `summary` is everything
    else worth knowing — name (if captured), urgency, context. We never
    fail this call for missing fields beyond what the signature requires.
    """
    with session() as s:
        ticket = CallbackTicket(
            ticket_number=_gen_ticket_number(),
            caller_phone=caller_phone or "unknown",
            topic=topic,
            summary=summary,
        )
        s.add(ticket)
        s.flush()
        return {
            "ok": True,
            "ticket_number": ticket.ticket_number,
            "message": "Ticket created. A team member will follow up shortly.",
        }


# ---------------------------------------------------------------------------
# Static troubleshooting tips — small, brand-safe playbook.

_TIPS: dict[tuple[str, str], dict[str, Any]] = {
    ("refrigerator", "not cooling"): {
        "steps": [
            "Make sure the fridge is plugged in and the outlet has power.",
            "Check that the temperature dial isn't set above 4 degrees Celsius or 40 Fahrenheit.",
            "Pull the unit out 4 to 6 inches from the wall so the back vents can breathe.",
        ],
        "safety_warning": None,
    },
    ("refrigerator", "leaking"): {
        "steps": [
            "Locate the drip pan under the unit and see if it's overflowing or cracked.",
            "Defrost frost on the back wall by unplugging for 4 hours.",
        ],
        "safety_warning": "If water touches an outlet, unplug at the breaker first.",
    },
    ("washer", "not draining"): {
        "steps": [
            "Run a rinse-and-spin cycle and listen for the pump.",
            "Check the drain hose for kinks at the back.",
            "Open the lint filter at the front-bottom panel and clear any debris.",
        ],
        "safety_warning": None,
    },
    ("washer", "leaking"): {
        "steps": [
            "Look under the unit for the source — front, back, or sides.",
            "Tighten the water inlet hoses at the back.",
            "Run an empty cycle and watch where water appears.",
        ],
        "safety_warning": None,
    },
    ("dryer", "no heat"): {
        "steps": [
            "Confirm it's set to a heat cycle, not air-fluff.",
            "Clean the lint trap and the outside vent — clogged vents trip the thermal fuse.",
        ],
        "safety_warning": "Lint blockages are a fire hazard; clean before reusing.",
    },
    ("dishwasher", "not cleaning"): {
        "steps": [
            "Remove and rinse the lower filter at the base of the tub.",
            "Run a hot tap at the sink for 20 seconds before starting a cycle.",
            "Use the rinse-aid dispenser and check it's not empty.",
        ],
        "safety_warning": None,
    },
}


_DEFAULT_TIPS = {
    "steps": [
        "Unplug the appliance for 30 seconds, then plug it back in to reset.",
        "Check the manual for any error codes shown on the display.",
    ],
    "safety_warning": None,
}


def _upload_link_base_url() -> str | None:
    base = (
        (
            os.environ.get("EMAIL_UPLOAD_BASE_URL")
            or settings.email_upload_base_url
            or os.environ.get("PUBLIC_BASE_URL")
            or settings.public_base_url
        )
        .strip()
        .rstrip("/")
    )
    if not base:
        return None
    if not base.startswith(("http://", "https://")):
        base = f"https://{base}"
    return base


def send_upload_link(email: str, *, stream_sid: str) -> dict[str, Any]:
    """Email the caller a unique photo-upload link for this call."""
    email = email.strip()
    if not email or "@" not in email:
        return {
            "ok": False,
            "error": "invalid_email",
            "message": "Invalid email address.",
        }

    base = _upload_link_base_url()
    if base is None:
        return {
            "ok": False,
            "error": "no_public_url",
            "message": "Upload links are not configured (EMAIL_UPLOAD_BASE_URL missing).",
        }

    if not settings.resend_api_key:
        return {
            "ok": False,
            "error": "no_resend_key",
            "message": "Email sending is not configured (RESEND_API_KEY missing).",
        }

    if not stream_sid or stream_sid == "unknown":
        return {"ok": False, "error": "no_call_row"}

    token = secrets.token_hex(16)  # 32-char hex — safe in email links
    with session() as s:
        call = s.query(Call).filter(Call.twilio_stream_sid == stream_sid).one_or_none()
        if call is None:
            return {"ok": False, "error": "no_call_row"}

        # Supersede any prior pending upload for this call.
        s.query(ImageUpload).filter(
            ImageUpload.call_id == call.id,
            ImageUpload.status == "pending",
        ).delete()

        upload = ImageUpload(token=token, call_id=call.id, email=email)
        s.add(upload)
        s.flush()

    upload_url = f"{base}/upload/{token}"
    try:
        send_upload_link_email(to_email=email, upload_url=upload_url)
    except Exception as exc:
        return {
            "ok": False,
            "error": "email_failed",
            "message": f"Could not send email: {exc}",
            "upload_url": upload_url,
            "status": "pending",
        }

    return {"ok": True, "sent": True, "status": "pending", "upload_url": upload_url}


_MIME_BY_SUFFIX = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
}


def check_upload_status(*, stream_sid: str) -> dict[str, Any]:
    """Return whether the caller has uploaded a photo (no vision analysis)."""
    if not stream_sid or stream_sid == "unknown":
        return {"status": "none"}

    with session() as s:
        call = s.query(Call).filter(Call.twilio_stream_sid == stream_sid).one_or_none()
        if call is None:
            return {"status": "none"}

        upload = (
            s.query(ImageUpload)
            .filter(ImageUpload.call_id == call.id)
            .order_by(ImageUpload.created_at.desc())
            .first()
        )
        if upload is None:
            return {"status": "none"}

        if upload.status == "complete" and upload.image_path:
            return {
                "status": "complete",
                "uploaded_at": upload.uploaded_at.isoformat()
                if upload.uploaded_at
                else None,
                "has_analysis": bool(upload.analysis_text),
            }
        if upload.status == "failed":
            return {
                "status": "failed",
                "message": "Photo upload did not save. Continue verbally.",
            }
        return {"status": "pending", "email": upload.email}


def analyze_appliance_photo(
    *, stream_sid: str, question: str | None = None
) -> dict[str, Any]:
    """Analyze the caller's uploaded photo with Gemini 3.5 Flash (not Live).

    Call after check_upload_status shows complete. Pass question for follow-ups
    (e.g. "What error code is on the display?"). Omit question for initial
    diagnostic overview.
    """
    if not stream_sid or stream_sid == "unknown":
        return {"ok": False, "error": "no_call_row"}

    with session() as s:
        call = s.query(Call).filter(Call.twilio_stream_sid == stream_sid).one_or_none()
        if call is None:
            return {"ok": False, "error": "no_call_row"}

        upload = (
            s.query(ImageUpload)
            .filter(ImageUpload.call_id == call.id)
            .order_by(ImageUpload.created_at.desc())
            .first()
        )
        if upload is None or upload.status != "complete" or not upload.image_path:
            return {
                "ok": False,
                "error": "no_photo",
                "message": "No photo uploaded yet. Use check_upload_status first.",
            }

        path = Path(upload.image_path)
        if not path.is_file():
            return {
                "ok": False,
                "error": "photo_missing",
                "message": "Photo file is missing. Ask the caller to upload again.",
            }

        mime_type = _MIME_BY_SUFFIX.get(path.suffix.lower(), "image/jpeg")
        image_bytes = path.read_bytes()
        upload_id = upload.id

    try:
        analysis = analyze_appliance_image(image_bytes, mime_type, question=question)
    except Exception as exc:
        return {
            "ok": False,
            "error": "vision_failed",
            "message": str(exc),
        }

    with session() as s:
        row = s.query(ImageUpload).filter(ImageUpload.id == upload_id).one()
        row.analysis_text = analysis

    return {"ok": True, "analysis": analysis}


def get_troubleshooting_tips(appliance: str, symptom: str) -> dict[str, Any]:
    """Return 2-3 brand-safe steps for the given appliance + symptom phrase.

    Matches loosely: any tip whose symptom appears in the caller's phrase wins.
    """
    appliance = appliance.lower().strip()
    symptom_l = symptom.lower()
    for (a, sy), tips in _TIPS.items():
        if a == appliance and sy in symptom_l:
            return tips
    return _DEFAULT_TIPS
