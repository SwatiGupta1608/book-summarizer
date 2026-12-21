"""Apply SQL migrations from backend/migrations/ in filename order.

    python -m app.migrate

Each file runs once, inside a transaction, and is recorded in schema_migrations.
To change the schema later, add 002_something.sql; never edit an applied file.
"""

import logging

from sqlalchemy import text

from .config import BACKEND_DIR, get_settings
from .db import engine
from .logging_setup import setup_logging

log = logging.getLogger("migrate")
MIGRATIONS_DIR = BACKEND_DIR / "migrations"


def migrate() -> list[str]:
    applied_now = []
    with engine.begin() as conn:
        conn.execute(text(
            "CREATE TABLE IF NOT EXISTS schema_migrations ("
            " version text PRIMARY KEY, applied_at timestamptz NOT NULL DEFAULT now())"
        ))
        # Serialize concurrent `migrate` runs (e.g. two containers starting together).
        conn.execute(text("SELECT pg_advisory_xact_lock(727274)"))
        done = set(conn.execute(text("SELECT version FROM schema_migrations")).scalars())
        for path in sorted(MIGRATIONS_DIR.glob("*.sql")):
            if path.name in done:
                continue
            log.info("applying migration", extra={"migration": path.name})
            # Hand the whole file to psycopg directly (same connection + transaction):
            # it allows multiple statements and, with no parameters, no '%' escaping.
            conn.connection.driver_connection.execute(path.read_text())
            conn.execute(text("INSERT INTO schema_migrations (version) VALUES (:v)"), {"v": path.name})
            applied_now.append(path.name)
    return applied_now


if __name__ == "__main__":
    setup_logging(get_settings().log_level)
    applied = migrate()
    log.info("migrations complete", extra={"applied": applied})
