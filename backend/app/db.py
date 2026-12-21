"""Database engine + session helpers (SQLAlchemy 2.0, synchronous, psycopg 3 driver).

Sync is deliberate: FastAPI runs plain `def` endpoints in a thread pool, and the
worker is a simple loop, so there is no async plumbing to reason about.
"""

from collections.abc import Iterator

from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from .config import get_settings

engine = create_engine(get_settings().database_url, pool_pre_ping=True)
SessionLocal = sessionmaker(engine, expire_on_commit=False)


def get_db() -> Iterator[Session]:
    """FastAPI dependency: one session per request, always closed afterwards."""
    with SessionLocal() as session:
        yield session
