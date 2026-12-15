"""Database engine + session + init.

Sync SQLAlchemy 2.0. Tool functions open a session via the `session()` context
manager and are dispatched from the voice loop through `asyncio.to_thread`
(so they don't block the event loop).
"""

from __future__ import annotations

import os
from contextlib import contextmanager
from typing import Iterator

from dotenv import load_dotenv
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session, sessionmaker

from app.models import Base

load_dotenv(".env")


DATABASE_URL = os.environ.get(
    "DATABASE_URL", "postgresql+psycopg://voiceops@localhost:5432/voiceops"
)


engine = create_engine(DATABASE_URL, pool_pre_ping=True, future=True)
SessionLocal = sessionmaker(bind=engine, expire_on_commit=False, autoflush=False)


@contextmanager
def session() -> Iterator[Session]:
    s = SessionLocal()
    try:
        yield s
        s.commit()
    except Exception:
        s.rollback()
        raise
    finally:
        s.close()


def init_db() -> None:
    """Create tables if missing, apply lightweight migrations, then seed.

    Imported here (not at top) so the seed module can import models freely.
    """
    Base.metadata.create_all(engine)
    _apply_migrations(engine)
    from app.seed import seed_if_empty

    seed_if_empty(engine)


# Each entry is a single DDL statement, guarded with IF [NOT] EXISTS so the
# whole block is safe to re-run on every boot. We use ad-hoc ALTERs rather
# than Alembic because the schema is small and the deploys are dev-style.
# When a column is ADDED to a model, append a statement here too —
# create_all() never alters existing tables.
_MIGRATIONS: tuple[str, ...] = (
    "ALTER TABLE technicians ADD COLUMN IF NOT EXISTS employee_id VARCHAR(32)",
    (
        "ALTER TABLE technicians ADD COLUMN IF NOT EXISTS employment_status "
        "VARCHAR(16) NOT NULL DEFAULT 'ACTIVE'"
    ),
    "ALTER TABLE technicians ADD COLUMN IF NOT EXISTS tier_level VARCHAR(16)",
    (
        "CREATE UNIQUE INDEX IF NOT EXISTS ix_technicians_employee_id "
        "ON technicians (employee_id)"
    ),
    (
        "CREATE INDEX IF NOT EXISTS ix_technicians_employment_status "
        "ON technicians (employment_status)"
    ),
)


def _apply_migrations(engine) -> None:
    with engine.begin() as conn:
        for stmt in _MIGRATIONS:
            conn.execute(text(stmt))
