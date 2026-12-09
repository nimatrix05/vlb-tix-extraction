"""Admin commands (run inside the container):
  python -m api_service featurestore migrate
  python -m api_service featurestore create-token --name bild-arunima --producer bild --scopes read,write:facts
  python -m api_service featurestore list-tokens | revoke-token --name X
  python -m api_service featurestore serve [--host 0.0.0.0] [--port 8000]

Local test on a PC without Docker (embedded PostgreSQL from the pip package pgserver, API on 127.0.0.1 only):
  python -m api_service featurestore serve-local [--port 8000] [--reset]
  python -m api_service featurestore create-token --local --name ... (and list-tokens / revoke-token --local)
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
    from ..argparse_de import german_argparse
    german_argparse()
    ap = argparse.ArgumentParser(prog="python -m api_service featurestore")
    sp = ap.add_subparsers(dest="cmd", required=True)
    sp.add_parser("migrate", help="Tabellen anlegen/aktualisieren")
    p = sp.add_parser("create-token", help="neues API-Token (wird EINMAL angezeigt)")
    p.add_argument("--name", required=True)
    p.add_argument("--scopes", default="read", help="kommagetrennt: read, write:facts, admin")
    p.add_argument("--producer", help="bild | text (nötig für write:facts)")
    p.add_argument("--local", action="store_true", help="die lokale Testdatenbank von serve-local verwenden")
    p = sp.add_parser("list-tokens")
    p.add_argument("--local", action="store_true", help="die lokale Testdatenbank von serve-local verwenden")
    p = sp.add_parser("revoke-token")
    p.add_argument("--name", required=True)
    p.add_argument("--local", action="store_true", help="die lokale Testdatenbank von serve-local verwenden")
    p = sp.add_parser("add-producer")
    p.add_argument("--name", required=True)
    p.add_argument("--description", default="")
    p = sp.add_parser("serve")
    p.add_argument("--host", default="0.0.0.0")
    p.add_argument("--port", type=int, default=8000)
    p.add_argument("--workers", type=int, default=2)
    p = sp.add_parser("serve-local", help="Test auf diesem PC ohne Docker: eingebettetes PostgreSQL + API auf 127.0.0.1")
    p.add_argument("--port", type=int, default=8000)
    p.add_argument("--data-dir", default=None, help=f"Standard: {default_dir()}")
    p.add_argument("--reset", action="store_true", help="die lokale Testdatenbank zuerst löschen (leer starten)")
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
        uvicorn.run("api_service.featurestore.main:app", host=a.host, port=a.port, workers=a.workers, proxy_headers=True)
        return 0
    if a.cmd == "migrate":
        print("angewendet:", migrate(cfg.database_url) or "nichts Neues")
        return 0
    migrate(cfg.database_url)
    with psycopg.connect(cfg.database_url, row_factory=dict_row) as conn:
        if a.cmd == "create-token":
            token = create_token(conn, a.name, [s.strip() for s in a.scopes.split(",") if s.strip()], a.producer)
            conn.commit()
            print(f"Token für {a.name} (wird einmal angezeigt - beim Client als FEATURE_STORE_TOKEN speichern):\n{token}")
        elif a.cmd == "list-tokens":
            for r in conn.execute("SELECT name, producer, scopes, created_at, revoked_at FROM api_tokens ORDER BY name"):
                print(r["name"], r["producer"] or "-", ",".join(r["scopes"]), r["created_at"].date(),
                      "REVOKED" if r["revoked_at"] else "")
        elif a.cmd == "revoke-token":
            n = conn.execute("UPDATE api_tokens SET revoked_at=now() WHERE name=%s AND revoked_at IS NULL",
                             (a.name,)).rowcount
            conn.commit()
            print("widerrufen" if n else "kein aktives Token mit diesem Namen")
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
        print(f"lokale Testdatenbank gelöscht: {data}")
    srv, url = start_local(data)
    try:
        new = ensure_tokens(url)
        print("\n" + "=" * 78)
        print(f"Lokaler Testspeicher: http://127.0.0.1:{a.port}   (Doku: http://127.0.0.1:{a.port}/docs)")
        print(f"Datenbankordner: {data}")
        if new:
            print("Tokens (werden einmal angezeigt - nur für diese lokale Testdatenbank):")
            for name, tok in new.items():
                print(f"  {name:<11} {tok}")
            print("Im bild_service-Fenster:  set FEATURE_STORE_TOKEN=<das bild-local-Token>")
            if a.reset:
                print("Dann alles erneut senden:  python -m bild_service push-observations --url "
                      f"http://127.0.0.1:{a.port} --resend-all")
        else:
            print("Tokens gibt es schon: list-tokens --local oder create-token --local --name ... --producer bild "
                  "--scopes read,write:facts (oder --reset, um leer zu starten)")
        print("Beenden mit Strg+C (die lokale Datenbank stoppt mit; ihre Daten bleiben bis --reset).")
        print("=" * 78 + "\n")
        uvicorn.run(create_app(Config(database_url=url), run_migrations=False), host="127.0.0.1", port=a.port)
    finally:
        srv.cleanup()
    return 0


if __name__ == "__main__":
    sys.exit(main())
