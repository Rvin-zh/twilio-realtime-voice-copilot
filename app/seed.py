"""Seed data for the technician + slot tables.

Idempotent: safe to call on every server start.

Design:
- 12 technicians across 10 zip codes (60614, 60601, 60615, 90001, 90002,
  10001, 10002, 10003, 30301, 30302).
- Roster is intentionally over-allocated so **every zip has at least 2
  active technicians** — required by the booking flow so a single tech being
  unavailable doesn't leave a zip uncovered.
- Each tech has 2-4 appliance specialties.
- Slot inventory: every ACTIVE tech gets up to ~42 unbooked future slots
  (3 daily windows over 14 days). `_top_up_future_slots` regenerates these
  on every server start so the demo never runs dry, and prunes stale past
  unbooked slots so the DB stays tidy.
"""

from __future__ import annotations

import logging
from collections import defaultdict
from datetime import datetime, timedelta, timezone

from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from app.models import (
    Appointment,
    AvailabilitySlot,
    ServiceArea,
    Specialty,
    Technician,
)


logger = logging.getLogger(__name__)

# Each zip code we advertise should have at least this many active technicians
# covering it. Falls below this and find_technicians can return zero on a
# single tech sick day, which lets booking calls fail silently.
MIN_TECHS_PER_ZIP = 2

# Per-appliance coverage floor. If an appliance is listed here, every zip
# must have at least this many active techs CERTIFIED for that appliance.
# Same warn-don't-crash behavior as the overall check.
MIN_TECHS_PER_ZIP_APPLIANCE: dict[str, int] = {
    "washer": 2,
}


# Roster. tier_level: Senior = HVAC-certified or 4-appliance multi-skilled;
# everyone else is Junior. employment_status starts as 'ACTIVE' for all —
# flip to 'ON_LEAVE' / 'INACTIVE' to take a tech offline (the agent filters).
# Coverage check per zip after this roster (active techs):
#   60614: Mark, Sarah, James         → 3
#   60601: Mark, Sarah, Anthony       → 3
#   60615: Mark, Sarah, James, Anthony→ 4
#   90001: Maria, David, Sofia        → 3
#   90002: Maria, David, Sofia        → 3
#   10001: Emily, Robert, Brandon     → 3
#   10002: Emily, Robert, Brandon     → 3
#   10003: Emily, Robert, Brandon     → 3
#   30301: Linda, Vanessa             → 2
#   30302: Linda, Vanessa             → 2
_TECHS = [
    {
        "employee_id": "EMP-001",
        "name": "Mark Lopez",
        "phone": "+13125550001",
        "tier_level": "Junior",
        "zip_codes": ["60614", "60601", "60615"],
        "appliances": ["refrigerator", "dishwasher", "oven"],
    },
    {
        "employee_id": "EMP-002",
        "name": "Sarah Chen",
        "phone": "+13125550002",
        "tier_level": "Junior",
        "zip_codes": ["60614", "60601", "60615"],
        "appliances": ["washer", "dryer", "dishwasher"],
    },
    {
        "employee_id": "EMP-003",
        "name": "James Williams",
        "phone": "+13125550003",
        "tier_level": "Senior",
        "zip_codes": ["60614", "60615"],
        "appliances": ["hvac", "refrigerator", "washer"],
    },
    {
        "employee_id": "EMP-004",
        "name": "Maria Rodriguez",
        "phone": "+12135550004",
        "tier_level": "Senior",
        "zip_codes": ["90001", "90002"],
        "appliances": ["refrigerator", "washer", "dryer", "oven"],
    },
    {
        "employee_id": "EMP-005",
        "name": "David Park",
        "phone": "+12135550005",
        "tier_level": "Junior",
        "zip_codes": ["90001", "90002"],
        "appliances": ["dishwasher", "microwave", "oven", "washer"],
    },
    {
        "employee_id": "EMP-006",
        "name": "Emily Johnson",
        "phone": "+12125550006",
        "tier_level": "Junior",
        "zip_codes": ["10001", "10002", "10003"],
        "appliances": ["refrigerator", "washer", "dryer"],
    },
    {
        "employee_id": "EMP-007",
        "name": "Robert Singh",
        "phone": "+12125550007",
        "tier_level": "Senior",
        "zip_codes": ["10001", "10002", "10003"],
        "appliances": ["hvac", "oven", "microwave"],
    },
    {
        "employee_id": "EMP-008",
        "name": "Linda Thompson",
        "phone": "+14045550008",
        "tier_level": "Senior",
        "zip_codes": ["30301", "30302"],
        "appliances": ["refrigerator", "washer", "dryer", "dishwasher"],
    },
    # Backup techs added so every zip has >=2 coverage.
    {
        "employee_id": "EMP-009",
        "name": "Anthony Patel",
        "phone": "+13125550009",
        "tier_level": "Senior",
        "zip_codes": ["60601", "60615"],
        "appliances": ["hvac", "washer", "dryer"],
    },
    {
        "employee_id": "EMP-010",
        "name": "Sofia Garcia",
        "phone": "+12135550010",
        "tier_level": "Senior",
        "zip_codes": ["90001", "90002"],
        "appliances": ["hvac", "refrigerator", "dishwasher"],
    },
    {
        "employee_id": "EMP-011",
        "name": "Brandon Lee",
        "phone": "+12125550011",
        "tier_level": "Junior",
        "zip_codes": ["10001", "10002", "10003"],
        "appliances": ["dishwasher", "microwave", "oven", "washer"],
    },
    {
        "employee_id": "EMP-012",
        "name": "Vanessa Walker",
        "phone": "+14045550012",
        "tier_level": "Senior",
        "zip_codes": ["30301", "30302"],
        "appliances": ["hvac", "oven", "microwave", "washer"],
    },
]


# Slot generation parameters. Tuned for a week of demo testing — wide
# enough that callers always have a "tomorrow morning" option AND a
# "next Saturday" option, dense enough that the proposer's preference
# matching (morning / afternoon / evening, weekday only, etc.) has real
# choices to make.
_SLOT_WINDOW_DAYS = 14         # how far ahead to lay out slots
_SLOT_HOURS_OF_DAY = (9, 13, 17)  # morning / afternoon / evening starts (UTC)
_SLOT_DURATION_HOURS = 2


def _make_slots(now: datetime) -> list[tuple[datetime, datetime]]:
    """Generate 2-hour slots spanning the next _SLOT_WINDOW_DAYS.

    Three windows per day at 9am / 1pm / 5pm UTC so callers asking for
    "morning", "afternoon", or "evening" all have real matches. Starts
    from +1 day so the soonest option is "tomorrow" — realistic for
    technician dispatch, no surprise same-hour bookings.
    """
    base = (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    slots = []
    for day_offset in range(_SLOT_WINDOW_DAYS):
        day_start = base + timedelta(days=day_offset)
        for hour in _SLOT_HOURS_OF_DAY:
            start = day_start.replace(hour=hour)
            slots.append((start, start + timedelta(hours=_SLOT_DURATION_HOURS)))
    return slots


def seed_if_empty(engine: Engine) -> None:
    """Idempotently sync the DB with _TECHS on every server start.

    - New technicians (by phone) get inserted with their service areas,
      specialties, AND fresh slots.
    - Existing technicians get any MISSING service areas / specialties added.
      Existing rows are never modified or removed — only additions.
    - Slots are only seeded for brand-new technicians; existing tech slots
      are left alone (they may have been booked).

    Safe to call on every server boot. Previously this was "seed only if
    table is empty", which silently skipped roster growth on restart.
    """
    with Session(engine) as s:
        by_phone = {
            t.phone: t for t in s.execute(select(Technician)).scalars().all()
        }
        now = datetime.now(timezone.utc)

        for row in _TECHS:
            phone = row["phone"]
            zips = row["zip_codes"]
            appliances = row["appliances"]
            tech = by_phone.get(phone)

            if tech is None:
                tech = Technician(
                    name=row["name"],
                    phone=phone,
                    employee_id=row["employee_id"],
                    employment_status="ACTIVE",
                    tier_level=row["tier_level"],
                )
                for z in zips:
                    tech.service_areas.append(ServiceArea(zip_code=z))
                for a in appliances:
                    tech.specialties.append(Specialty(appliance=a))
                for start_at, end_at in _make_slots(now):
                    tech.slots.append(
                        AvailabilitySlot(start_at=start_at, end_at=end_at, booked=False)
                    )
                s.add(tech)
                continue

            # Backfill new employment columns on rows that pre-date the
            # schema change. We only fill if missing — never overwrite an
            # operator's manual edit (e.g. someone flipped a tech to
            # ON_LEAVE in the DB).
            if tech.employee_id is None:
                tech.employee_id = row["employee_id"]
            if tech.tier_level is None:
                tech.tier_level = row["tier_level"]

            existing_areas = {sa.zip_code for sa in tech.service_areas}
            for z in zips:
                if z not in existing_areas:
                    tech.service_areas.append(ServiceArea(zip_code=z))

            existing_specs = {sp.appliance for sp in tech.specialties}
            for a in appliances:
                if a not in existing_specs:
                    tech.specialties.append(Specialty(appliance=a))

        s.commit()

    _top_up_future_slots(engine)
    _check_zip_coverage(engine)


# Minimum number of UNBOOKED FUTURE slots each ACTIVE tech should have at
# any moment. find_technicians ignores past + booked slots, so if a tech
# has none in the future the proposer reports "no availability" even
# though the tech is on the roster. Set comfortably below the per-tech
# _make_slots() output (~42) so top-up has headroom to grow back as
# demos book chunks of inventory.
_MIN_FUTURE_SLOTS = 30


def _top_up_future_slots(engine: Engine) -> None:
    """Keep every ACTIVE tech topped up with future slots, and prune stale
    past unbooked slots so the table stays tidy. Idempotent — safe on every
    server boot.

    Two passes:
      1. Delete unbooked slots whose start_at is already in the past.
         Booked past slots are kept as audit history.
      2. For each ACTIVE tech with fewer than _MIN_FUTURE_SLOTS unbooked
         future slots, generate from _make_slots() and append any whose
         start_at isn't already present (de-dup vs booked future slots
         too — we don't want two slots at the same time-of-day).

    Why this is necessary: seed_if_empty only generates slots for brand-
    new techs. Existing techs would keep their original tight 4-day window
    forever, and a few days later every slot is in the past — the proposer
    reports "no availability" even though the roster is fully staffed.
    """
    with Session(engine) as s:
        now = datetime.now(timezone.utc)
        # Prune stale unbooked slots in bulk. Skip any slot referenced by
        # an appointment row (FK constraint) — cancelled appointments set
        # slot.booked=false but keep the appointment row for audit, so the
        # FK is still live. Booked past slots also stay; both kept as
        # history.
        referenced_slot_ids = select(Appointment.slot_id).where(
            Appointment.slot_id.is_not(None)
        )
        pruned = s.execute(
            AvailabilitySlot.__table__.delete().where(
                AvailabilitySlot.start_at < now,
                AvailabilitySlot.booked == False,  # noqa: E712 (SQL needs ==)
                AvailabilitySlot.id.not_in(referenced_slot_ids),
            )
        ).rowcount

        techs = (
            s.execute(
                select(Technician).where(Technician.employment_status == "ACTIVE")
            )
            .scalars()
            .all()
        )
        added_total = 0
        for tech in techs:
            future_unbooked = [
                sl for sl in tech.slots
                if not sl.booked and sl.start_at > now
            ]
            shortfall = _MIN_FUTURE_SLOTS - len(future_unbooked)
            if shortfall <= 0:
                continue
            existing_starts = {sl.start_at for sl in tech.slots}
            for start_at, end_at in _make_slots(now):
                if shortfall <= 0:
                    break
                if start_at in existing_starts:
                    continue
                tech.slots.append(
                    AvailabilitySlot(
                        start_at=start_at, end_at=end_at, booked=False,
                    )
                )
                existing_starts.add(start_at)
                added_total += 1
                shortfall -= 1
        if pruned or added_total:
            s.commit()
            logger.info(
                "Slot inventory: pruned %d stale, added %d fresh "
                "across %d active tech(s)",
                pruned, added_total, len(techs),
            )


def _check_zip_coverage(engine: Engine) -> None:
    """Verify per-zip and per-(zip, appliance) coverage floors.

    Run after every seed sync. Doesn't raise — a partial roster is better
    than a server that won't start — but the warning is loud enough to
    catch in startup logs or alerting.

    Checks:
    - Every zip has >= MIN_TECHS_PER_ZIP active techs.
    - For each appliance in MIN_TECHS_PER_ZIP_APPLIANCE, every zip has
      that many active techs certified for it.
    """
    with Session(engine) as s:
        rows = s.execute(
            select(ServiceArea.zip_code, Technician.id, Specialty.appliance)
            .join(Technician, Technician.id == ServiceArea.technician_id)
            .join(Specialty, Specialty.technician_id == Technician.id)
            .where(Technician.employment_status == "ACTIVE")
        ).all()

    by_zip: dict[str, set[int]] = defaultdict(set)
    by_zip_app: dict[tuple[str, str], set[int]] = defaultdict(set)
    for zip_code, tech_id, appliance in rows:
        by_zip[zip_code].add(tech_id)
        by_zip_app[(zip_code, appliance)].add(tech_id)

    gaps = sorted(
        (z, len(ids)) for z, ids in by_zip.items() if len(ids) < MIN_TECHS_PER_ZIP
    )
    for z, n in gaps:
        logger.warning(
            "Coverage gap: zip %s has %d active tech(s), expected >= %d",
            z, n, MIN_TECHS_PER_ZIP,
        )

    app_gaps: list[tuple[str, str, int, int]] = []
    for appliance, floor in MIN_TECHS_PER_ZIP_APPLIANCE.items():
        for zip_code in by_zip:
            n = len(by_zip_app.get((zip_code, appliance), set()))
            if n < floor:
                app_gaps.append((zip_code, appliance, n, floor))
    for z, app, n, floor in sorted(app_gaps):
        logger.warning(
            "Coverage gap: zip %s has %d active %s tech(s), expected >= %d",
            z, n, app, floor,
        )

    if not gaps and not app_gaps:
        appliance_floor_summary = (
            " (incl. " + ", ".join(
                f"{a}>={n}" for a, n in MIN_TECHS_PER_ZIP_APPLIANCE.items()
            ) + ")"
            if MIN_TECHS_PER_ZIP_APPLIANCE else ""
        )
        logger.info(
            "Coverage check OK: all %d zip(s) have >= %d active tech(s)%s",
            len(by_zip), MIN_TECHS_PER_ZIP, appliance_floor_summary,
        )
