"""SQLAlchemy 2.0 models for VoiceOps Support voice agent.

The schema is small but normalized: technicians have many service_areas (zip
codes) and many specialties (appliance types), and many availability_slots.
Appointments link a slot to a customer; the slot's `booked` flag prevents
double-booking via a SELECT ... FOR UPDATE in the tool.
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import (
    Boolean,
    DateTime,
    ForeignKey,
    Index,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


APPLIANCES = (
    "refrigerator",
    "washer",
    "dryer",
    "dishwasher",
    "oven",
    "microwave",
    "hvac",
)


class Base(DeclarativeBase):
    pass


class Technician(Base):
    __tablename__ = "technicians"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(120))
    phone: Mapped[str] = mapped_column(String(32))
    # Stable internal employee identifier (e.g. "EMP-001"). Unique, indexed.
    # Nullable so an ALTER on a live DB doesn't fail on legacy rows; the
    # seeder backfills any rows still missing it on next boot.
    employee_id: Mapped[str | None] = mapped_column(
        String(32), unique=True, index=True, nullable=True
    )
    # Operational eligibility gate. The agent's find/book/reschedule paths
    # MUST filter on employment_status == 'ACTIVE' — never trust a stale
    # boolean elsewhere. Values: 'ACTIVE' | 'ON_LEAVE' | 'INACTIVE'.
    employment_status: Mapped[str] = mapped_column(
        String(16),
        default="ACTIVE",
        server_default="ACTIVE",
        index=True,
    )
    # Optional skill tier. Hook for "this complex appliance needs a senior
    # tech" routing — currently informational, not filtered on.
    # Values typically: 'Junior' | 'Senior'.
    tier_level: Mapped[str | None] = mapped_column(String(16), nullable=True)

    service_areas: Mapped[list["ServiceArea"]] = relationship(
        back_populates="technician", cascade="all, delete-orphan"
    )
    specialties: Mapped[list["Specialty"]] = relationship(
        back_populates="technician", cascade="all, delete-orphan"
    )
    slots: Mapped[list["AvailabilitySlot"]] = relationship(
        back_populates="technician", cascade="all, delete-orphan"
    )


class ServiceArea(Base):
    __tablename__ = "service_areas"
    __table_args__ = (UniqueConstraint("technician_id", "zip_code"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    technician_id: Mapped[int] = mapped_column(
        ForeignKey("technicians.id", ondelete="CASCADE"), index=True
    )
    zip_code: Mapped[str] = mapped_column(String(10), index=True)

    technician: Mapped[Technician] = relationship(back_populates="service_areas")


class Specialty(Base):
    __tablename__ = "specialties"
    __table_args__ = (UniqueConstraint("technician_id", "appliance"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    technician_id: Mapped[int] = mapped_column(
        ForeignKey("technicians.id", ondelete="CASCADE"), index=True
    )
    appliance: Mapped[str] = mapped_column(String(32), index=True)

    technician: Mapped[Technician] = relationship(back_populates="specialties")


class AvailabilitySlot(Base):
    __tablename__ = "availability_slots"

    id: Mapped[int] = mapped_column(primary_key=True)
    technician_id: Mapped[int] = mapped_column(
        ForeignKey("technicians.id", ondelete="CASCADE"), index=True
    )
    start_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    end_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    booked: Mapped[bool] = mapped_column(Boolean, default=False, index=True)

    technician: Mapped[Technician] = relationship(back_populates="slots")


class Appointment(Base):
    __tablename__ = "appointments"
    __table_args__ = (
        # Only ONE scheduled appointment may exist per slot. Cancelled rows
        # are exempt so the slot can be re-booked. Partial unique indexes
        # are a Postgres feature; we express it via postgresql_where.
        Index(
            "uq_appointments_slot_scheduled",
            "slot_id",
            unique=True,
            postgresql_where=text("status = 'scheduled'"),
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    slot_id: Mapped[int] = mapped_column(ForeignKey("availability_slots.id"))
    technician_id: Mapped[int] = mapped_column(ForeignKey("technicians.id"))
    customer_phone: Mapped[str] = mapped_column(String(32), index=True)
    customer_name: Mapped[str] = mapped_column(String(120))
    # Caller-provided 5-digit zip. Captured at book time (the same value the
    # model passes to find_technicians). Nullable so the ALTER on the live
    # DB doesn't fail on legacy rows; new bookings always populate it.
    zip_code: Mapped[str | None] = mapped_column(String(10), nullable=True, index=True)
    appliance: Mapped[str] = mapped_column(String(32))
    symptom_summary: Mapped[str] = mapped_column(Text)
    # Freeform string for anything specific worth remembering about this
    # visit — brand, model number, gate code, parking, prior repair, etc.
    # Optional; the model only sets it when the caller volunteers something.
    details: Mapped[str | None] = mapped_column(Text, nullable=True)
    confirmation_code: Mapped[str] = mapped_column(String(16), unique=True)
    # 'scheduled' (default) | 'cancelled'. Reschedules keep the same row +
    # confirmation_code and just swap slot_id, so they stay 'scheduled'.
    status: Mapped[str] = mapped_column(
        String(16), default="scheduled", server_default="scheduled", index=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=datetime.utcnow
    )


class CallbackTicket(Base):
    """Human-in-the-loop escalation for home-services requests we don't
    handle directly (plumbing, garage door, etc.). Created by the agent
    via create_callback_ticket when the ask is in-domain but outside our
    appliance-repair scope. A human team-member picks these up async.
    """

    __tablename__ = "callback_tickets"

    id: Mapped[int] = mapped_column(primary_key=True)
    # Human-friendly code spoken back to the caller (e.g. TKT-A1B2C3).
    # Phone-safe alphabet, same approach as Appointment.confirmation_code.
    ticket_number: Mapped[str] = mapped_column(String(16), unique=True)
    caller_phone: Mapped[str] = mapped_column(String(32), index=True)
    # Short description of what they need — "plumbing leak under sink",
    # "garage door not opening", "furniture assembly". Free-text.
    topic: Mapped[str] = mapped_column(String(200))
    # Everything else worth knowing — name, urgency, context from the
    # call. Written by the agent at ticket-creation time.
    summary: Mapped[str] = mapped_column(Text)
    # 'open' (default) | 'contacted' | 'closed'. The agent only ever
    # creates 'open' tickets; the human follow-up team flips status.
    status: Mapped[str] = mapped_column(
        String(16), default="open", server_default="open", index=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=datetime.utcnow
    )


class Call(Base):
    __tablename__ = "calls"

    id: Mapped[int] = mapped_column(primary_key=True)
    twilio_stream_sid: Mapped[str] = mapped_column(String(64), unique=True)
    caller_phone: Mapped[str] = mapped_column(String(32))
    started_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=datetime.utcnow
    )
    ended_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    appointment_id: Mapped[int | None] = mapped_column(
        ForeignKey("appointments.id"), nullable=True
    )
    # Rolling summary written by the side-channel CallSummarizer (Gemini Flash
    # over the live transcript). Re-injected into the system instruction on
    # session (re)connect so long calls survive context-window trimming.
    summary: Mapped[str | None] = mapped_column(Text, nullable=True)
    key_facts: Mapped[dict | None] = mapped_column(JSONB, nullable=True)

    image_uploads: Mapped[list["ImageUpload"]] = relationship(
        back_populates="call", cascade="all, delete-orphan"
    )


class ImageUpload(Base):
    """Tier 3: one photo-upload request tied to an active call."""

    __tablename__ = "image_uploads"

    id: Mapped[int] = mapped_column(primary_key=True)
    token: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    call_id: Mapped[int] = mapped_column(
        ForeignKey("calls.id", ondelete="CASCADE"), index=True
    )
    email: Mapped[str] = mapped_column(String(255))
    # pending | complete (photo stored) | failed
    status: Mapped[str] = mapped_column(String(16), default="pending", index=True)
    analysis_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    image_path: Mapped[str | None] = mapped_column(String(512), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=datetime.utcnow
    )
    uploaded_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    call: Mapped[Call] = relationship(back_populates="image_uploads")
