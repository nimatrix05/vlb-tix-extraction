"""Run endpoints: start the Bild workflow for ONE book with a GET request and get its facts back as JSON.

    python -m api_service runs [--port 8001]     (token from env RUN_API_TOKEN)

    GET /v1/run-book?asin=3498007122          start run-book for this book (or isbn=..., or title=...&author=...)
        &gemini=confirmed                       also send the book's images to Gemini (default: OCR only)
        &wait=true                              answer when the run is done (default: at once, with a run_id)
        &force=true                             run again although this book was run successfully today
        &new_visit=true                         a new VLB-TIX visit although the book was visited today
        &db=send                                afterwards write the book to the central MariaDB via the DB service
                                                (default: db_service_auto_send in config.json, normally off)
    GET /v1/runs/{run_id}                      status; when done: summary + the book's facts as JSON
    GET /v1/db-send?isbn=...|asin=...          write a book already in the local database to the central MariaDB
    GET /v1/runs                               the runs since the server started
    GET /v1/health                             no token needed

The run calls bild_service and does what `run-book --no-push` does: VLB-TIX visit, images, OCR + word rules, Gemini (only if confirmed),
facts saved in the local database. The answer holds the book's JSON in the format for the central database
(katalogprodukt-v2, see docs/datenvertrag_katalogprodukt.md) and the facts new in this run; the same files are written
to outputs/run_book/<run_id>/. Nothing is sent to the fact store. With db=send (or /v1/db-send) the book goes to the
central MariaDB through the DB service (bild_service.evidence.db_service: released images first, then the delivery,
then its import status); the key comes only from the environment variable BAI_KEY_BILD_EXTRAKTION.

Safety: listens on 127.0.0.1 only. Every call except health needs `Authorization: Bearer <RUN_API_TOKEN>` (token only
from the environment - never in a URL, a file or the log). One run at a time (the VLB-TIX browser profile can be used
once), and a repeated GET for the same book returns the run going on, or today's successful one, instead of starting
another. Your manual VLB-TIX login is used as it is: an expired session ends the run with status needs_login (log in
yourself with vlbtix-login). Gemini needs gemini=confirmed in the request because nobody is there to answer the
"send images?" question; the budget and approval settings in config.json still apply.
"""
# no "from __future__ import annotations": FastAPI reads the endpoint annotations at runtime
import json
import os
import re
import secrets
import sys
import threading
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Callable

from bild_service import db as dbm
from bild_service.config import Settings
from bild_service.db import now
from bild_service.util import log

TOKEN_ENV = "RUN_API_TOKEN"
HOST = "127.0.0.1"
DEFAULT_PORT = 8001
OUT_DIR = "run_book"
DONE_OK = ("extracted",)                       # run-book status of a complete run without push
_RUN_ID = re.compile(r"^rb-\d{8}-\d{6}-[0-9a-f]{6}$")


class NeedsChoice(Exception):
    """A title search found several books: the caller has to pick one (&pick=N)."""
    def __init__(self, hits: list[dict]):
        super().__init__("mehrere Bücher gefunden")
        self.hits = hits


class Busy(Exception):
    def __init__(self, run: "Run"):
        super().__init__(run.run_id)
        self.run = run


@dataclass
class Run:
    run_id: str
    request: dict
    key: tuple
    started_at: str
    status: str = "running"
    result: dict = field(default_factory=dict)
    done: threading.Event = field(default_factory=threading.Event)

    def view(self, full: bool = True) -> dict:
        if self.status == "running":
            return {"run_id": self.run_id, "status": "running", "request": self.request,
                    "started_at": self.started_at, "poll": f"/v1/runs/{self.run_id}"}
        if full:
            return self.result
        return {k: self.result.get(k) for k in ("run_id", "status", "request", "started_at", "finished_at", "isbn13",
                                                "asin")}


def _key(req: dict) -> tuple:
    return tuple(req.get(k) for k in ("asin", "isbn", "title", "author", "pick", "gemini", "new_visit"))


def _new_id() -> str:
    return f"rb-{datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S')}-{secrets.token_hex(3)}"


def _hit(n: int, h: dict) -> dict:
    return {"pick": n, **{k: h.get(k) for k in ("ean", "title", "author", "publisher", "release_date")}}


class Registry:
    """The runs of this server. `runner` and `run_kwargs` replace run_book's VLB-TIX, OCR and Gemini parts in tests."""

    def __init__(self, settings: Settings, runner: Callable | None = None, run_kwargs: dict | None = None,
                 db_kwargs: dict | None = None):
        self.s = settings
        self.runner = runner
        self.run_kwargs = dict(run_kwargs or {})
        self.db_kwargs = dict(db_kwargs or {})     # tests: transport, sleep, clock of the DB-service client
        self.runs: dict[str, Run] = {}
        self.lock = threading.Lock()
        self.db_lock = threading.Lock()            # one DB-service delivery at a time

    def running(self) -> Run | None:
        return next((r for r in self.runs.values() if r.status == "running"), None)

    def start(self, req: dict, force: bool = False) -> tuple[Run, str]:
        """(run, how): how = started | running (same book, still going) | reused (done today). Busy: other book."""
        key = _key(req)
        with self.lock:
            cur = self.running()
            if cur and cur.key == key:
                return cur, "running"
            if cur:
                raise Busy(cur)
            if not force:
                today = now()[:10]
                prev = [r for r in self.runs.values()
                        if r.key == key and r.status in DONE_OK and r.started_at[:10] == today]
                if prev:
                    return prev[-1], "reused"
            run = Run(run_id=_new_id(), request=req, key=key, started_at=now())
            self.runs[run.run_id] = run
        threading.Thread(target=self._execute, args=(run,), name=run.run_id, daemon=True).start()
        log.info("Lauf-API: %s gestartet für %s", run.run_id, {k: v for k, v in req.items() if v})
        return run, "started"

    def get(self, run_id: str) -> dict | None:
        if run_id in self.runs:
            return self.runs[run_id].view()
        if not _RUN_ID.match(run_id):              # never a path: only ids this server makes
            return None
        f = self.s.path(self.s.outputs_dir) / OUT_DIR / run_id / "run.json"
        return json.loads(f.read_text(encoding="utf-8")) if f.is_file() else None

    # -------------------------------------------------------------------------------------------- one run
    def _execute(self, run: Run) -> None:
        from bild_service.evidence import runbook as rb
        if sys.platform == "win32":                # Playwright starts the browser as a subprocess: Proactor loop
            import asyncio
            asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())
        req = run.request
        folder = self.s.path(self.s.outputs_dir) / OUT_DIR / run.run_id
        out: dict = {"run_id": run.run_id, "status": "failed", "request": req, "started_at": run.started_at}
        conn = None
        try:
            conn = dbm.connect(self.s.db_path)
            dbm.init_db(conn)
            last_id = conn.execute("SELECT COALESCE(MAX(observation_id), 0) FROM observations").fetchone()[0]
            kw = dict(self.run_kwargs)
            search = kw.pop("searcher", None) or (lambda s, q: rb._search(s, q, False))
            hits: list[dict] = []

            def searcher(s, q):
                found = search(s, q)
                hits[:] = found
                return found

            def ask(_question):                    # title search: one hit is taken, several must be picked
                if len(hits) == 1:
                    return ""
                raise NeedsChoice(list(hits))

            confirmed = req["gemini"] == "confirmed"
            res = (self.runner or rb.run_book)(
                conn, self.s, asin=req.get("asin"), isbn=req.get("isbn"),
                query=" ".join(x for x in (req.get("title"), req.get("author")) if x) or None, pick=req.get("pick"),
                force_visit=bool(req.get("new_visit")), gemini_mode=None if confirmed else "off",
                gemini_confirmed=confirmed, push_enabled=False, ask=ask, searcher=searcher, **kw)
            out |= self._result(conn, res, last_id, folder)
            if req.get("db") == "send" and out.get("status") in DONE_OK and out.get("isbn13"):
                out["db_service"] = self.send_db(conn, isbns=[out["isbn13"]], run_id=run.run_id)
        except NeedsChoice as e:
            out |= {"status": "choose", "hits": [_hit(i, h) for i, h in enumerate(e.hits, 1)],
                    "error": f"{len(e.hits)} Bücher gefunden - die Anfrage mit &pick=N wiederholen"}
        except ValueError as e:                    # wrong ASIN/ISBN, unknown e-book ASIN, ...
            out |= {"status": "failed", "error": str(e)[:500]}
        except Exception as e:                     # anything else: reported, full trace in logs/pipeline.log
            log.exception("Lauf-API: %s fehlgeschlagen", run.run_id)
            out |= {"status": "failed", "error": f"{type(e).__name__}: {str(e)[:400]}"}
        finally:
            if conn is not None:
                conn.close()
        out.setdefault("finished_at", now())
        folder.mkdir(parents=True, exist_ok=True)
        out.setdefault("files", {})["run"] = str(folder / "run.json")
        (folder / "run.json").write_text(json.dumps(out, ensure_ascii=False, indent=2, default=str) + "\n",
                                         encoding="utf-8")
        with self.lock:
            run.result, run.status = out, out["status"]
        run.done.set()
        log.info("Lauf-API: %s -> %s", run.run_id, run.status)

    def send_db(self, conn, asins=None, isbns=None, run_id: str | None = None, wait: bool = True, force: bool = False,
                images: bool | None = None) -> dict:
        """Write one book to the central MariaDB through the DB service. Never raises: a problem is in the answer
        (status error), the run itself stays as it was."""
        from bild_service.evidence import db_service as dbs
        try:
            with self.db_lock:
                res = dbs.send_books(conn, self.s, asins=asins, isbns=isbns, run_id=run_id, wait=wait, force=force,
                                     images=images, **self.db_kwargs)
        except dbs.ServiceError as e:              # no key, unreachable, key refused
            return {"status": "error", "problem": "db_service", "error": str(e)[:500]}
        except ValueError as e:                    # book not in the local database, bad run id
            return {"status": "error", "problem": "book", "error": str(e)[:500]}
        except Exception as e:                     # reported; full trace in logs/pipeline.log
            log.exception("Lauf-API: Lieferung an den DB-Dienst fehlgeschlagen")
            return {"status": "error", "problem": "other", "error": f"{type(e).__name__}: {str(e)[:400]}"}
        r = res["results"][0] if res["results"] else {}
        keep = ("isbn13", "status", "submission_id", "replay", "http_status", "idempotency_key", "images",
                "processing_summary", "errors", "warnings")
        return {k: r[k] for k in keep if k in r} | {"service_url": res["service_url"], "run_id": res["run_id"],
                                                     "report": res["report_file"]}

    def _result(self, conn, res: dict, last_id: int, folder) -> dict:
        from bild_service.evidence.katalog_export import export_katalog
        ean = res.get("isbn13")
        out = {"status": res.get("status"), "finished_at": res.get("finished_at") or now(), "isbn13": ean,
               "asin": res.get("asin"),
               "steps": {k: res[k] for k in ("visit", "extraction", "badges", "notes", "error") if res.get(k)},
               "summary_text": res.get("summary_text"), "files": {"summary": res.get("summary_file")}}
        if out["status"] not in DONE_OK or not ean:
            return out                             # needs_login, not_found, no_hits ...: no facts to show
        markers = set(self.s.feature_store_skip_attributes)
        new = conn.execute("SELECT obs_key, attribute FROM observations WHERE isbn13=? AND observation_id>? "
                           "ORDER BY observation_id", (ean, last_id)).fetchall()
        out["new_in_this_run"] = {"facts": sum(a not in markers for _, a in new),
                                  "processing_notes": sum(a in markers for _, a in new),
                                  "obs_keys": [k for k, a in new if a not in markers]}
        export_katalog(conn, self.s, isbns=[ean], out_dir=str(folder / "katalog"), archive=False)
        path = folder / "katalog" / "produkte" / f"{ean}.json"
        out["katalogprodukt"] = json.loads(path.read_text(encoding="utf-8"))
        out["files"]["katalog_json"] = str(path)
        return out


# ------------------------------------------------------------------------------------------------ HTTP
def create_app(settings: Settings, registry: Registry | None = None, token: str | None = None):
    from typing import Literal, Optional

    from fastapi import Depends, FastAPI, HTTPException, Query
    from fastapi.responses import JSONResponse
    from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

    from bild_service.isbn import to_isbn13
    secret = (token if token is not None else os.environ.get(TOKEN_ENV, "")).encode("utf-8")
    reg = registry or Registry(settings)
    bearer = HTTPBearer(auto_error=False)
    app = FastAPI(title="Ein Buch durchlaufen lassen (Bild-Workflow)", version="run-api-v1",
                  description="run-book für ein Buch starten (VLB-TIX-Bilder -> OCR-/Gemini-Fakten, gespeichert in der lokalen "
                              "Datenbank) und die Fakten als JSON zurückbekommen (katalogprodukt-v2). Auf Authorize "
                              f"klicken und den Wert von {TOKEN_ENV} einfügen.")

    def auth(cred: Optional[HTTPAuthorizationCredentials] = Depends(bearer)) -> None:
        if not secret or cred is None or not secrets.compare_digest(cred.credentials.encode("utf-8"), secret):
            raise HTTPException(401, f"Token fehlt oder ist falsch (Authorization: Bearer <{TOKEN_ENV}>)")

    @app.get("/v1/health", tags=["meta"])
    def health():
        cur = reg.running()
        return {"status": "ok", "running": cur.run_id if cur else None}

    @app.get("/v1/run-book", tags=["runs"], dependencies=[Depends(auth)])
    def start_run(asin: Optional[str] = None, isbn: Optional[str] = None, title: Optional[str] = None,
                  author: Optional[str] = None, pick: Optional[int] = Query(None, ge=1),
                  gemini: Literal["off", "confirmed"] = "off", wait: bool = False, force: bool = False,
                  new_visit: bool = False, timeout: int = Query(1800, ge=1, le=7200),
                  db: Optional[Literal["off", "send"]] = None):
        """Start the workflow for one book. Without wait=true the answer comes at once (status running, run_id);
        poll /v1/runs/{run_id}. With wait=true it comes when the run is done (at most `timeout` seconds)."""
        asin, isbn, title, author = (x.strip() if x and x.strip() else None for x in (asin, isbn, title, author))
        if sum(x is not None for x in (asin, isbn, title)) != 1:
            raise HTTPException(422, "genau eines von asin, isbn oder title angeben")
        if author and not title:
            raise HTTPException(422, "author nur zusammen mit title")
        if asin:
            asin = asin.upper().replace("-", "")
            if not re.fullmatch(r"[0-9A-Z]{10}", asin):
                raise HTTPException(422, f"eine ASIN hat 10 Buchstaben/Ziffern: {asin}")
        if isbn and not to_isbn13(isbn):
            raise HTTPException(422, f"keine gültige ISBN/EAN: {isbn}")
        if pick and not title:
            raise HTTPException(422, "pick nur zusammen mit title")
        req = {"asin": asin, "isbn": to_isbn13(isbn) if isbn else None, "title": title, "author": author,
               "pick": pick, "gemini": gemini, "new_visit": new_visit,
               "db": db or ("send" if settings.db_service_auto_send else "off")}
        try:
            run, how = reg.start(req, force=force)
        except Busy as b:
            raise HTTPException(409, f"ein anderes Buch läuft gerade ({b.run.run_id}, gestartet {b.run.started_at}) - "
                                     "erneut versuchen, wenn es fertig ist") from None
        if wait:
            run.done.wait(timeout)
        return JSONResponse(run.view() | {"how": how}, status_code=202 if run.status == "running" else 200)

    @app.get("/v1/runs/{run_id}", tags=["runs"], dependencies=[Depends(auth)])
    def get_run(run_id: str):
        r = reg.get(run_id)
        if r is None:
            raise HTTPException(404, f"kein Lauf {run_id}")
        return r

    @app.get("/v1/db-send", tags=["db"], dependencies=[Depends(auth)])
    def db_send(asin: Optional[str] = None, isbn: Optional[str] = None, wait: bool = True, force: bool = False,
                images: Optional[bool] = None):
        """Write a book that is already in the local database to the central MariaDB through the DB service:
        released images, then the delivery, then (wait=true) its import status. Unchanged books already imported are
        skipped (status UNCHANGED) unless force=true."""
        asin, isbn = (x.strip() if x and x.strip() else None for x in (asin, isbn))
        if (asin is None) == (isbn is None):
            raise HTTPException(422, "genau eines von asin oder isbn angeben")
        if asin:
            asin = asin.upper().replace("-", "")
            if not re.fullmatch(r"[0-9A-Z]{10}", asin):
                raise HTTPException(422, f"eine ASIN hat 10 Buchstaben/Ziffern: {asin}")
        if isbn and not to_isbn13(isbn):
            raise HTTPException(422, f"keine gültige ISBN/EAN: {isbn}")
        conn = dbm.connect(settings.db_path)
        try:
            dbm.init_db(conn)
            res = reg.send_db(conn, asins=[asin] if asin else None, isbns=[to_isbn13(isbn)] if isbn else None,
                              wait=wait, force=force, images=images)
        finally:
            conn.close()
        if res.get("status") == "error":
            return JSONResponse(res, status_code={"book": 404, "db_service": 502}.get(res.get("problem"), 500))
        return res

    @app.get("/v1/runs", tags=["runs"], dependencies=[Depends(auth)])
    def list_runs():
        return {"runs": [r.view(full=False) for r in reg.runs.values()]}

    return app


def serve(settings: Settings, port: int = DEFAULT_PORT, host: str = HOST) -> None:
    """Start the run endpoints. host stays 127.0.0.1 on a PC; the container listens on 0.0.0.0 inside and Docker
    publishes the port to 127.0.0.1 of the host only (deploy/bild/docker-compose.yml)."""
    token = os.environ.get(TOKEN_ENV, "")
    if len(token) < 16:
        raise ValueError(f"zuerst die Umgebungsvariable {TOKEN_ENV} setzen (mindestens 16 Zeichen):\n "
                         ' python -c "import secrets; print(secrets.token_urlsafe(32))"\n  '
                         f"setx {TOKEN_ENV} <der ausgegebene Wert>      (danach ein neues CMD-Fenster öffnen)")
    try:
        import uvicorn
        import fastapi  # noqa: F401
    except ImportError:
        raise ValueError("die Lauf-Endpunkte brauchen FastAPI und uvicorn: pip install \"fastapi>=0.115,<1\" "
                         "\"uvicorn[standard]>=0.30,<1\"") from None
    shown = "127.0.0.1" if host == "0.0.0.0" else host
    print(f"Lauf-API auf http://{shown}:{port}   (ausprobieren: http://{shown}:{port}/docs)   Strg+C beendet sie")
    if host != HOST:
        print(f"Lauscht auf {host}: erreichbar für alle, die diese Adresse erreichen. In Docker ist das in Ordnung, wenn "
              "der Port nur auf 127.0.0.1 veröffentlicht ist; überall sonst gehört HTTPS davor.")
    uvicorn.run(create_app(settings, token=token), host=host, port=port, log_level="info")
