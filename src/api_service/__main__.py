"""python -m api_service <service> ...

    python -m api_service runs [--port 8001] [--host 127.0.0.1] [--root .] [-v]
                                                               run endpoints (GET /v1/run-book ...), token RUN_API_TOKEN
    python -m api_service featurestore <command> ...           fact store: serve-local, create-token, list-tokens,
                                                               revoke-token, migrate, serve (details: --help)
"""
import argparse
import sys
from pathlib import Path


def build_parser() -> argparse.ArgumentParser:
    from .argparse_de import german_argparse
    german_argparse()
    ap = argparse.ArgumentParser(prog="python -m api_service", description="Alle HTTP-Endpunkte des Bild-Workflows")
    sp = ap.add_subparsers(dest="cmd", required=True)
    p = sp.add_parser("runs", help="Lauf-Endpunkte: GET /v1/run-book?asin=... startet den Workflow für ein Buch und liefert "
                                   "seine Fakten als JSON; Token aus der Umgebungsvariablen RUN_API_TOKEN; nur 127.0.0.1")
    p.add_argument("--port", type=int, default=8001)
    p.add_argument("--host", default="127.0.0.1", help="Standard 127.0.0.1 (nur dieser PC); das Docker-Image nutzt "
                                                       "0.0.0.0 im Container, veröffentlicht auf 127.0.0.1 des Hosts")
    p.add_argument("--root", default=".", help="Projektordner (Standard: aktueller Ordner)")
    p.add_argument("-v", "--verbose", action="store_true")
    sp.add_parser("featurestore", add_help=False,
                  help="gemeinsamer Faktenspeicher (PostgreSQL): python -m api_service featurestore --help")
    return ap


def runs(args) -> int:
    from bild_service import util
    from bild_service.config import load_settings
    from bild_service.util import setup_logging

    from .runs import serve
    settings = load_settings(Path(args.root))
    setup_logging(settings.path(settings.log_dir), args.verbose)
    util.CSV_DELIMITER = settings.csv_delimiter
    try:
        serve(settings, port=args.port, host=args.host)
    except ValueError as e:                       # no token, FastAPI missing ...: short message, no trace
        print(f"FEHLER: {e}", file=sys.stderr)
        return 1
    return 0


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv[:1] == ["featurestore"]:              # the fact store has its own commands
        from .featurestore.__main__ import main as featurestore_main
        return featurestore_main(argv[1:])
    args = build_parser().parse_args(argv)
    return runs(args)


if __name__ == "__main__":
    sys.exit(main())
