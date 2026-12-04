"""Admin commands (run inside the container):
  python -m featurestore migrate
  python -m featurestore create-token --name bild-arunima --producer bild --scopes read,write:facts
  python -m featurestore list-tokens | revoke-token --name X
  python -m featurestore serve [--host 0.0.0.0] [--port 8000]

Local test on a PC without Docker (embedded PostgreSQL from the pip package pgserver, API on 127.0.0.1 only):
  python -m featurestore serve-local [--port 8000] [--reset]
  python -m featurestore create-token --local --name ... (and list-tokens / revoke-token --local)
"""
from __future__ import annotations

import argparse
import sys

import psycopg
from psycopg.rows import dict_row

from .auth import create_token
from .config import Config
from .db import migrate
from .local import default_dir, ensure_tokens, start_local


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m featurestore")
    sp = ap.add_subparsers(dest="cmd", required=True)
    sp.add_parser("migrate", help="create/upgrade the tables")
    p = sp.add_parser("create-token", help="new API token (shown ONCE)")
    p.add_argument("--name", required=True)
    p.add_argument("--scopes", default="read", help="comma-separated: read, write:facts, admin")
    p.add_argument("--producer", help="bild | text (required for write:facts)")
    p.add_argument("--local", action="store_true", help="use the local test database of serve-local")
    p = sp.add_parser("list-tokens")
    p.add_argument("--local", action="store_true", help="use the local test database of serve-local")
    p = sp.add_parser("revoke-token")
    p.add_argument("--name", required=True)
    p.add_argument("--local", action="store_true", help="use the local test database of serve-local")
    p = sp.add_parser("add-producer")
    p.add_argument("--name", required=True)
    p.add_argument("--description", default="")
    p = sp.add_parser("serve")
    p.add_argument("--host", default="0.0.0.0")
    p.add_argument("--port", type=int, default=8000)
    p.add_argument("--workers", type=int, default=2)
    p = sp.add_parser("serve-local", help="test on this PC without Docker: embedded PostgreSQL + API on 127.0.0.1")
    p.add_argument("--port", type=int, default=8000)
    p.add_argument("--data-dir", default=None, help=f"default: {default_dir()}")
    p.add_argument("--reset", action="store_true", help="delete the local test database first (start empty)")
    a = ap.parse_args(argv)
    if a.cmd == "serve-local":
        return serve_local(a)
    if getattr(a, "local", False):
        srv, url = start_local(default_dir())          # stops again at the end unless serve-local is using it
        try:
            return run(a, Config(database_url=url))
        finally:
            srv.cleanup()
    return run(a, Config.from_env())


def run(a, cfg: Config) -> int:
    if a.cmd == "serve":
        import uvicorn
        migrate(cfg.database_url)
        uvicorn.run("featurestore.main:app", host=a.host, port=a.port, workers=a.workers, proxy_headers=True)
        return 0
    if a.cmd == "migrate":
        print("applied:", migrate(cfg.database_url) or "nothing new")
        return 0
    migrate(cfg.database_url)
    with psycopg.connect(cfg.database_url, row_factory=dict_row) as conn:
        if a.cmd == "create-token":
            token = create_token(conn, a.name, [s.strip() for s in a.scopes.split(",") if s.strip()], a.producer)
            conn.commit()
            print(f"Token for {a.name} (shown once - store it as FEATURE_STORE_TOKEN on the client):\n{token}")
        elif a.cmd == "list-tokens":
            for r in conn.execute("SELECT name, producer, scopes, created_at, revoked_at FROM api_tokens ORDER BY name"):
                print(r["name"], r["producer"] or "-", ",".join(r["scopes"]), r["created_at"].date(),
                      "REVOKED" if r["revoked_at"] else "")
        elif a.cmd == "revoke-token":
            n = conn.execute("UPDATE api_tokens SET revoked_at=now() WHERE name=%s AND revoked_at IS NULL",
                             (a.name,)).rowcount
            conn.commit()
            print("revoked" if n else "no active token with that name")
        elif a.cmd == "add-producer":
            conn.execute("INSERT INTO producers(name, description) VALUES (%s, %s) ON CONFLICT DO NOTHING",
                         (a.name, a.description))
            conn.commit()
            print("ok")
    return 0


def serve_local(a) -> int:
    import shutil

    import uvicorn

    from .api import create_app
    data = default_dir() if a.data_dir is None else __import__("pathlib").Path(a.data_dir).resolve()
    if a.reset and data.exists():
        shutil.rmtree(data)
        print(f"local test database deleted: {data}")
    srv, url = start_local(data)
    try:
        new = ensure_tokens(url)
        print("\n" + "=" * 78)
        print(f"Local test store: http://127.0.0.1:{a.port}   (docs: http://127.0.0.1:{a.port}/docs)")
        print(f"Database folder:  {data}")
        if new:
            print("Tokens (shown once - for this local test database only):")
            for name, tok in new.items():
                print(f"  {name:<11} {tok}")
            print("In the pipeline window:  set FEATURE_STORE_TOKEN=<the bild-local token>")
            if a.reset:
                print("Then send everything again:  python -m pipeline push-observations --url "
                      f"http://127.0.0.1:{a.port} --resend-all")
        else:
            print("Tokens exist already: list-tokens --local, or create-token --local --name ... --producer bild "
                  "--scopes read,write:facts (or --reset to start empty)")
        print("Stop with Ctrl+C (the local database stops too; its data stays until --reset).")
        print("=" * 78 + "\n")
        uvicorn.run(create_app(Config(database_url=url), run_migrations=False), host="127.0.0.1", port=a.port)
    finally:
        srv.cleanup()
    return 0


if __name__ == "__main__":
    sys.exit(main())
