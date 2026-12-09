"""Local test mode: an embedded PostgreSQL (pip package `pgserver`, no Docker, no admin rights) in a folder of the
user's profile, so the Bild workflow can push to a real store on the same PC. Not for the shared/team store."""
from __future__ import annotations

from pathlib import Path

import psycopg
from psycopg.rows import dict_row

from .auth import create_token
from .db import migrate

DB = "featurestore"


def default_dir() -> Path:
    try:
        from platformdirs import user_data_dir
        return Path(user_data_dir("vlbtix-featurestore", appauthor=False)) / "local_pgdata"
    except ImportError:
        return Path.home() / ".vlbtix-featurestore" / "local_pgdata"


def start_local(data_dir: Path, keep_running: bool = False):
    """Start (or attach to) the embedded server; create the UTF8 database; apply migrations. Returns (server, url)."""
    try:
        import pgserver
    except ImportError:
        raise SystemExit("Der lokale Testmodus braucht das eingebettete PostgreSQL: pip install -r requirements-local.txt")
    data_dir.parent.mkdir(parents=True, exist_ok=True)
    srv = pgserver.get_server(data_dir, cleanup_mode=None if keep_running else "stop")
    with psycopg.connect(srv.get_uri(), autocommit=True) as conn:
        if not conn.execute("SELECT 1 FROM pg_database WHERE datname=%s", (DB,)).fetchone():
            conn.execute(f"CREATE DATABASE {DB} ENCODING 'UTF8' TEMPLATE template0")
    url = srv.get_uri(DB)
    migrate(url)
    return srv, url


def ensure_tokens(url: str) -> dict[str, str]:
    """On an empty local store create one token per workflow; returns the new tokens (empty if some exist)."""
    with psycopg.connect(url, row_factory=dict_row) as conn:
        if conn.execute("SELECT 1 FROM api_tokens LIMIT 1").fetchone():
            return {}
        out = {"bild-local": create_token(conn, "bild-local", ["read", "write:facts"], "bild"),
               "text-local": create_token(conn, "text-local", ["read", "write:facts"], "text")}
        conn.commit()
        return out
