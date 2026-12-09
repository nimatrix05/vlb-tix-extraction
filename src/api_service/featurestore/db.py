"""Database access: a connection pool and plain-SQL migrations (featurestore/migrations/NNN_name.sql, in order)."""
from __future__ import annotations

from pathlib import Path

import psycopg
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

MIGRATIONS = Path(__file__).parent / "migrations"


def make_pool(url: str, min_size: int = 1, max_size: int = 10) -> ConnectionPool:
    return ConnectionPool(url, min_size=min_size, max_size=max_size, kwargs={"row_factory": dict_row}, open=True)


def migrate(url: str) -> list[str]:
    """Apply migrations that are not applied yet. Safe to run at every start."""
    applied_now = []
    with psycopg.connect(url, autocommit=False) as conn:
        enc = conn.execute("SHOW server_encoding").fetchone()[0]
        enc = enc.decode() if isinstance(enc, bytes) else enc
        if enc.upper() not in ("UTF8", "UTF-8"):
            raise RuntimeError(f"die Datenbankkodierung ist {enc}; mit ENCODING 'UTF8' anlegen (Buchtitel sind deutsch)")
        conn.execute("CREATE TABLE IF NOT EXISTS schema_migrations (version TEXT PRIMARY KEY, "
                     "applied_at TIMESTAMPTZ NOT NULL DEFAULT now())")
        conn.execute("SELECT pg_advisory_xact_lock(424242)")          # two API workers starting at once
        done = {r[0] for r in conn.execute("SELECT version FROM schema_migrations")}
        for f in sorted(MIGRATIONS.glob("*.sql")):
            if f.stem in done:
                continue
            conn.execute(f.read_text(encoding="utf-8"))
            conn.execute("INSERT INTO schema_migrations(version) VALUES (%s)", (f.stem,))
            applied_now.append(f.stem)
        conn.commit()
    return applied_now
