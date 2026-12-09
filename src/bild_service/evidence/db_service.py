"""send-db: die Daten des Bild-Workflows über den DB-Dienst (BAI) in die zentrale MariaDB schreiben.

    python -m bild_service send-db --isbn 9783...        (Schlüssel nur aus der Umgebungsvariablen BAI_KEY_BILD_EXTRAKTION)

Der Workflow verbindet sich nie selbst mit MariaDB. Er schickt HTTP-Anfragen an den DB-Dienst, der als Einziger schreibt
(Anleitung "Bild-Extraktion -> MariaDB: DB service integration guide"). Je Buchausgabe drei Schritte:
  1. freigegebene Bilder hochladen     POST /api/v1/files                      nur Bilder mit "basis: approved"
  2. die Lieferung senden              POST /api/v1/ingestions                 Umschlag 1.0 + katalogprodukt-v2
  3. auf das Importergebnis warten     GET  /api/v1/ingestions/{submission_id} IMPORTED / PARTIAL / QUARANTINED / FAILED

Die Lieferung ist die Datei aus export-katalog, mit den dort ausgelassenen Wiederholungen wieder eingesetzt, wo der Dienst
sie je Eintrag liest (collected_at, vollständige Evidenz, evidence_type, OCR-Volltext). Werte, Rohtexte und Evidenzen
bleiben unverändert; nichts wird erfunden. Bilder ohne Freigabe ("basis: Testing ...") werden nie hochgeladen; sie gehen
mit archive_allowed: false in die Lieferung und bleiben nur lokal (Freigabe nachtragen: approve-images, rights.py).

Schlüssel des Lieferumschlags: bild_<run_id>_<isbn13>. Ein erneutes Senden desselben JSON nach einer Zeitüberschreitung
ist sicher (der Dienst antwortet mit replay). Was an welchen Dienst ging, steht in der lokalen Tabelle
db_service_deliveries; unveränderte, schon importierte Bücher werden beim nächsten Mal übersprungen (--force sendet sie
trotzdem). Der Schlüssel steht nie in einer Datei, einem Bericht oder im Log.
"""
from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import secrets
import sqlite3
import tempfile
import time
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable
from urllib.parse import urlsplit

from ..config import Settings
from ..db import now
from ..util import log
from . import katalog_export as kx

KEY_ENV = "BAI_KEY_BILD_EXTRAKTION"
URL_ENV = "BAI_URL"
HTTP_ENV = "BAI_ALLOW_HTTP"
WORKFLOW = "bild_extraktion"
ENVELOPE_VERSION = "1.0"
DEFAULT_URL = "http://127.0.0.1:8000"
CONTAINER_URL = "http://host.docker.internal:8000"
LOCAL_HOSTS = ("127.0.0.1", "localhost", "::1", "host.docker.internal")
RELEASE_MARK = "basis: approved"
OPEN = ("RECEIVED", "PROCESSING")
DONE = ("IMPORTED", "PARTIAL")                 # delivered: the same data is not sent again
SKIP_IF_SAME = DONE + OPEN
MIME = {"JPEG": "image/jpeg", "JPG": "image/jpeg", "PNG": "image/png", "WEBP": "image/webp", "GIF": "image/gif"}
MAX_DELIVERY = 25 * 1024 * 1024
MAX_FILE = 50 * 1024 * 1024
RETRY_WAIT = (2.0, 5.0, 10.0)                  # seconds between attempts after a timeout, 429 or 5xx
POLL_EVERY = 2.0
MAX_BAD_IN_A_ROW = 3                           # books in a row the service did not answer -> stop the run
OUT_DIR = "db_service"
_KEY_CHARS = re.compile(r"^[A-Za-z0-9._:/-]{1,191}$")
_SUBMISSION = re.compile(r"^[A-Za-z0-9._:-]{1,100}$")
_TS = re.compile(r"^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}")
_OFFSET = re.compile(r"(Z|[+-]\d{2}:?\d{2})$")

TABLES = """
CREATE TABLE IF NOT EXISTS db_service_deliveries (
    delivery_id INTEGER PRIMARY KEY AUTOINCREMENT,
    service TEXT NOT NULL, service_url TEXT NOT NULL, isbn13 TEXT NOT NULL, run_id TEXT NOT NULL,
    idempotency_key TEXT NOT NULL, payload_hash TEXT NOT NULL, submission_id TEXT, http_status INTEGER,
    status TEXT NOT NULL, replay INTEGER NOT NULL DEFAULT 0,
    images_uploaded INTEGER NOT NULL DEFAULT 0, images_not_released INTEGER NOT NULL DEFAULT 0,
    images_problem INTEGER NOT NULL DEFAULT 0, summary_json TEXT, errors_json TEXT,
    sent_at TEXT NOT NULL, finished_at TEXT);
CREATE INDEX IF NOT EXISTS db_service_deliveries_book ON db_service_deliveries(service, isbn13);
"""


class ServiceError(RuntimeError):
    """Stops the whole run: no or wrong key, unusable address, service not reachable."""


class BookError(RuntimeError):
    """Stops this book only (e.g. an upload the service keeps refusing to answer); it is tried again next time."""


class Transient(BookError):
    """The service did not answer (timeout, connection lost, 429, 5xx) after all attempts."""


# ------------------------------------------------------------------------------------------------ address + key
def service_url(settings: Settings, override: str | None = None) -> str:
    """--url, else env BAI_URL, else db_service_url in config.json, else 127.0.0.1:8000 (container: host.docker.internal).
    Plain http only to this computer / the Docker host, unless allowed (company network)."""
    raw = override or os.environ.get(URL_ENV) or settings.db_service_url \
        or (CONTAINER_URL if os.environ.get("BILD_CONTAINER") == "1" else DEFAULT_URL)
    url = raw.strip().strip('"').strip("'").rstrip("/")
    p = urlsplit(url)
    if p.username or p.password or p.query or p.fragment:
        raise ServiceError(f"die Adresse des DB-Dienstes darf weder Benutzer, Passwort noch Query enthalten (der "
                           f"Schlüssel gehört in {KEY_ENV})")
    if p.scheme not in ("http", "https") or not p.hostname:
        raise ServiceError(f"keine brauchbare Adresse des DB-Dienstes: {url}")
    allow = settings.db_service_allow_http or os.environ.get(HTTP_ENV, "").strip().lower() in ("1", "true", "yes")
    if p.scheme == "http" and p.hostname not in LOCAL_HOSTS and not allow:
        raise ServiceError(f"{url} nutzt http zu einem anderen Rechner: nur im Firmennetz erlaubt, mit "
                           f"\"db_service_allow_http\": true in config.json oder {HTTP_ENV}=1; sonst https verwenden")
    return url


def read_key() -> str:
    """The key of this workflow from the environment only, checked so a copy/paste slip gives a clear message."""
    key = os.environ.get(KEY_ENV, "").strip().strip('"').strip("'")
    if not key:
        raise ServiceError(f"die Umgebungsvariable {KEY_ENV} setzen (der Wert steht beim DB-Dienst in "
                           "secrets\\client_keys.env; nie in config.json, Code oder Chat)")
    if any(ch.isspace() for ch in key) or not key.isascii() or not key.isprintable():
        raise ServiceError(f"{KEY_ENV} enthält Leerzeichen, Zeilenumbrüche oder Sonderzeichen - nur den Schlüssel kopieren")
    return key


def service_id(url: str) -> str:
    return hashlib.sha256(url.rstrip("/").lower().encode()).hexdigest()[:16]


def new_run_id() -> str:
    return f"sd-{datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S')}-{secrets.token_hex(3)}"


def make_client(settings: Settings, url: str, key: str, transport=None):
    import httpx
    local = urlsplit(url).hostname in LOCAL_HOSTS
    return httpx.Client(base_url=url, headers={"X-API-Key": key, "User-Agent": "bild-service-send-db"},
                        timeout=settings.db_service_timeout_s, trust_env=not local, follow_redirects=False,
                        transport=transport)


# ------------------------------------------------------------------------------------------------ the delivery
def released(src: dict) -> bool:
    """Same rule as the service: archive_allowed wins, otherwise a rights_note with 'basis: approved'."""
    if isinstance(src.get("archive_allowed"), bool):
        return src["archive_allowed"]
    return RELEASE_MARK in (src.get("rights_note") or "").lower()


def to_delivery(doc: dict) -> dict:
    """One export file (export-katalog) in the form the DB service imports. The fields left out there because a
    parent level carries them are put back where the service reads them per entry: collected_at, the full evidence,
    evidence_type, the built raw_text of preview listings, OCR full_text. `value` stays inherited (the service's rule).
    Local-only fields (local archive path, local archive status, export time) are dropped."""
    rows = iter(kx.restore_observations(doc))
    p = copy.deepcopy(doc)
    p.pop("export", None)                            # the export time would make each resend look like new data
    p.pop("schema_version", None)                    # travels as payload_version in the envelope
    product = p["product"]
    product.setdefault("ean", product["isbn13"])     # a book's EAN-13 is its ISBN-13 (same digits)
    for src in p["sources"]:
        for f in src.get("findings", []):
            for e in f["found_by"]:
                r = next(rows)
                if r["obs_key"] != e.get("obs_key"):
                    raise RuntimeError(f"Befunde in falscher Reihenfolge wiederhergestellt ({src['source_key']})")
                if r.get("collected_at") is not None:
                    e.setdefault("collected_at", r["collected_at"])
                if r["evidence"] is not None or "evidence" in e:
                    e["evidence"] = r["evidence"]
                if r.get("raw_text") is not None:
                    e.setdefault("raw_text", r["raw_text"])
                etype = e.get("evidence_type") or kx.FIXED_EVIDENCE_TYPE.get(e.get("extraction_method"))
                if etype:
                    e["evidence_type"] = etype
        if src.get("ocr"):
            src["ocr"] = [kx._ocr_restored(o) for o in src["ocr"]]
        if src.get("source_type") == "vlbtix_image":
            src.pop("storage_ref", None)
            src.pop("archive_status", None)          # set after the upload
            if "sha256" in src or "rights_note" in src:
                src["archive_allowed"] = released(src)
    return p


def precheck(payload: dict) -> tuple[list[str], list[str]]:
    """(errors, warnings) the service would quarantine for or report. Errors: the delivery is not sent."""
    errors, warnings = [], []
    if not payload.get("product", {}).get("isbn13"):
        errors.append("product.isbn13 fehlt")
    keys = [s.get("source_key") for s in payload.get("sources", [])]
    dup = sorted({k for k in keys if keys.count(k) > 1})
    if dup:
        errors.append("doppelter source_key: " + ", ".join(map(str, dup[:5])))
    if any(not k for k in keys) or any(not s.get("source_type") for s in payload.get("sources", [])):
        errors.append("eine Quelle ohne source_key oder source_type")
    caps = [c.get("capture_id") for c in payload.get("captures", [])]
    dupc = sorted({c for c in caps if caps.count(c) > 1}, key=str)
    if dupc:
        errors.append("doppelte capture_id: " + ", ".join(map(str, dupc[:5])))
    known = set(caps)
    unknown = sorted({c for s in payload.get("sources", []) for c in s.get("captures", []) if c not in known}, key=str)
    if unknown:
        warnings.append("Quellen nennen unbekannte Besuche: " + ", ".join(map(str, unknown[:5])))
    if any(not f.get("attribute") for s in payload.get("sources", []) for f in s.get("findings", [])):
        errors.append("ein Befund ohne attribute")
    naive = naive_timestamps(payload)
    if naive:
        warnings.append(f"{naive} Zeitstempel ohne Zeitzone (der Dienst speichert sie leer)")
    return errors, warnings


def naive_timestamps(obj) -> int:
    if isinstance(obj, dict):
        return sum(naive_timestamps(v) for v in obj.values())
    if isinstance(obj, list):
        return sum(naive_timestamps(v) for v in obj)
    return int(isinstance(obj, str) and bool(_TS.match(obj)) and not _OFFSET.search(obj))


def envelope(payload: dict, run_id: str, produced_at: str) -> dict:
    isbn = payload["product"]["isbn13"]
    key = f"bild_{run_id}_{isbn}"
    if not _KEY_CHARS.match(key):
        raise ValueError(f"run_id passt nicht in den Lieferschlüssel (erlaubt: A-Z a-z 0-9 . _ : / -): {run_id}")
    return {"schema_version": ENVELOPE_VERSION, "workflow": WORKFLOW, "payload_version": kx.SCHEMA_VERSION,
            "run_id": run_id, "idempotency_key": key, "produced_at": produced_at,
            "entity": {"entity_type": "book", "isbn13": isbn}, "payload": payload}


def payload_hash(payload: dict, images: bool) -> str:
    return hashlib.sha256(json.dumps({"payload": payload, "images": images}, sort_keys=True, ensure_ascii=False,
                                     default=str).encode("utf-8")).hexdigest()


# ------------------------------------------------------------------------------------------------ HTTP
def _body(r) -> dict:
    try:
        b = r.json()
    except ValueError:
        return {}
    return b if isinstance(b, dict) else {"answer": b}


def _error_text(r) -> str:
    b = _body(r)
    for k in ("error", "detail", "message", "validation_errors"):
        if b.get(k):
            v = b[k]
            return (v if isinstance(v, str) else json.dumps(v, ensure_ascii=False, default=str))[:800]
    return (r.text or "")[:300]


def _request(client, method: str, url: str, sleep: Callable[[float], None], **kw):
    """One call with retries on timeouts, lost connections, 429 and 5xx (resending is safe: uploads are stored by
    content hash, deliveries by idempotency key). 401/403 stop the whole run."""
    import httpx
    last = ""
    for attempt in range(len(RETRY_WAIT) + 1):
        try:
            r = client.request(method, url, **kw)
        except httpx.TransportError as e:
            last = type(e).__name__
        else:
            if r.status_code == 401:
                raise ServiceError(f"der DB-Dienst lehnt den Schlüssel ab (HTTP 401): {KEY_ENV} prüfen")
            if r.status_code == 403:
                raise ServiceError(f"der DB-Dienst verweigert {method} {url} (HTTP 403): {_error_text(r)}")
            if r.status_code < 500 and r.status_code != 429:
                return r
            last = f"HTTP {r.status_code}"
        if attempt < len(RETRY_WAIT):
            sleep(RETRY_WAIT[attempt])
    raise Transient(f"{method} {url}: keine Antwort ({last}) nach {len(RETRY_WAIT) + 1} Versuchen")


def preflight(client, base: str) -> None:
    """Reachable and the key valid? One read call, nothing is sent."""
    import httpx
    try:
        r = client.get("/api/v1/ingestions", params={"limit": 1})
    except httpx.TransportError as e:
        hint = (" - läuft der DB-Dienst auf dem Docker-Host? Auf einem Linux-Server siehe deploy/bild/README.md "
                "(DB-Dienst)") if os.environ.get("BILD_CONTAINER") == "1" else \
            " - läuft der DB-Dienst (scripts\\restart_services.cmd)? Sonst --url angeben"
        raise ServiceError(f"DB-Dienst unter {base} nicht erreichbar ({type(e).__name__}){hint}") from None
    if r.status_code == 401:
        raise ServiceError(f"der DB-Dienst lehnt den Schlüssel ab (HTTP 401): {KEY_ENV} prüfen")
    if r.status_code == 403:
        raise ServiceError(f"der Schlüssel darf keine Lieferungen lesen (HTTP 403): ist es der Schlüssel des Bild-Workflows?")
    if r.status_code != 200:
        raise ServiceError(f"DB-Dienst unter {base} antwortet mit HTTP {r.status_code}: {_error_text(r)}")


def _upload_one(client, settings: Settings, src: dict, sleep) -> tuple[str, str]:
    """(outcome, detail): archived (new | dedup), missing, hash_mismatch, refused."""
    rel = src.get("local_path") or ""
    path = settings.path(settings.images_dir) / rel
    if not rel or not path.is_file():
        return "missing", "Bilddatei fehlt"
    fmt = (src.get("format") or path.suffix.lstrip(".")).upper()
    mime = MIME.get(fmt)
    if not mime:
        return "refused", f"Format {fmt} nimmt der Dienst nicht an"
    data = path.read_bytes()
    if len(data) > MAX_FILE:
        return "refused", "größer als 50 MB"
    if hashlib.sha256(data).hexdigest() != src["sha256"]:
        return "hash_mismatch", "Datei weicht von ihrem gespeicherten Hash ab"
    r = _request(client, "POST", "/api/v1/files", sleep, files={"file": (path.name, data, mime)},
                 data={"category": "image", "archive_allowed": "true", "sha256": src["sha256"]})
    if r.status_code in (200, 201):
        if _body(r).get("sha256") != src["sha256"]:
            raise BookError(f"Upload {src['source_key']}: der Dienst meldet einen anderen Hash")
        return "archived", "dedup" if r.status_code == 200 else "new"
    if r.status_code in (413, 415, 422):
        return "refused", f"HTTP {r.status_code}: {_error_text(r)}"
    raise BookError(f"Upload {src['source_key']}: HTTP {r.status_code}: {_error_text(r)}")


def upload_images(client, settings: Settings, payload: dict, cache: dict, sleep, upload: bool = True,
                  dry_run: bool = False) -> dict:
    """Upload each released image of this delivery (once per SHA-256 per run) BEFORE the delivery and mark its
    source archived. Images without release are never uploaded."""
    st = {"uploaded": 0, "already_stored": 0, "not_released": 0, "not_uploaded": 0, "problem": 0, "problems": []}
    for src in payload["sources"]:
        if src.get("source_type") != "vlbtix_image" or "sha256" not in src:
            continue
        if not src.get("archive_allowed"):
            st["not_released"] += 1
            continue
        if not upload or dry_run:
            st["not_uploaded"] += 1
            continue
        sha = src["sha256"]
        if sha not in cache:
            cache[sha] = _upload_one(client, settings, src, sleep)
            fresh = True
        else:
            fresh = False
        outcome, detail = cache[sha]
        if outcome == "archived":
            src["archive_status"] = "archived"
            st["uploaded" if fresh and detail == "new" else "already_stored"] += 1
            continue
        if outcome in ("missing", "hash_mismatch"):
            src["archive_status"] = outcome          # the service records the source as UNAVAILABLE
        st["problem"] += 1
        st["problems"].append({"source_key": src["source_key"], "problem": outcome, "detail": detail})
    return st


def deliver(client, body: bytes, sleep) -> tuple[int, dict]:
    r = _request(client, "POST", "/api/v1/ingestions", sleep, content=body,
                 headers={"Content-Type": "application/json"})
    b = _body(r)
    if r.status_code >= 400:
        b.setdefault("_error", _error_text(r))
    return r.status_code, b


def wait_for(client, submission_id: str, wait_s: float, sleep, clock: Callable[[], float] = time.monotonic) -> dict:
    """Poll the delivery until it is no longer RECEIVED/PROCESSING, at most wait_s seconds."""
    if not _SUBMISSION.match(submission_id or ""):
        raise BookError(f"unerwartete submission_id: {str(submission_id)[:60]}")
    end = clock() + wait_s
    while True:
        r = _request(client, "GET", f"/api/v1/ingestions/{submission_id}", sleep)
        if r.status_code != 200:
            raise BookError(f"Status von {submission_id}: HTTP {r.status_code}: {_error_text(r)}")
        info = _body(r)
        if info.get("status") not in OPEN or clock() >= end:
            return info
        sleep(POLL_EVERY)


# ------------------------------------------------------------------------------------------------ local log
def _unchanged(conn: sqlite3.Connection, service: str, isbn: str, h: str) -> bool:
    row = conn.execute("SELECT payload_hash, status FROM db_service_deliveries WHERE service=? AND isbn13=? "
                       "ORDER BY delivery_id DESC LIMIT 1", (service, isbn)).fetchone()
    return bool(row) and row[0] == h and row[1] in SKIP_IF_SAME


def _record(conn: sqlite3.Connection, service: str, base: str, r: dict) -> None:
    conn.execute("INSERT INTO db_service_deliveries(service, service_url, isbn13, run_id, idempotency_key, payload_hash, "
                 "submission_id, http_status, status, replay, images_uploaded, images_not_released, images_problem, "
                 "summary_json, errors_json, sent_at, finished_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                 (service, base, r["isbn13"], r["run_id"], r["idempotency_key"], r["payload_hash"], r.get("submission_id"),
                  r.get("http_status"), r["status"], int(bool(r.get("replay"))), r["images"].get("uploaded", 0),
                  r["images"].get("not_released", 0), r["images"].get("problem", 0),
                  json.dumps(r.get("processing_summary"), ensure_ascii=False, default=str)
                  if r.get("processing_summary") is not None else None,
                  json.dumps(r.get("errors"), ensure_ascii=False, default=str) if r.get("errors") else None,
                  r["sent_at"], r.get("finished_at")))
    conn.commit()


def _apply_status(r: dict, info: dict) -> None:
    r["status"] = info.get("status") or r["status"]
    if info.get("processing_summary") is not None:
        r["processing_summary"] = info["processing_summary"]
    errs = info.get("validation_errors") or info.get("errors")
    if errs:
        r["errors"] = errs
    if r["status"] not in OPEN:
        r["finished_at"] = now()


# ------------------------------------------------------------------------------------------------ main
def send_books(conn: sqlite3.Connection, settings: Settings, asins=None, isbns=None, all_books: bool = False,
               since: str | None = None, run_id: str | None = None, dry_run: bool = False, wait: bool = True,
               images: bool | None = None, force: bool = False, url: str | None = None, limit: int | None = None,
               save_json: bool = False, transport=None, sleep: Callable[[float], None] = time.sleep,
               clock: Callable[[], float] = time.monotonic) -> dict:
    """Deliver the selected books to the DB service: upload released images, send one delivery per book, wait for its
    import result. dry_run builds and checks the deliveries and writes them to outputs/db_service/<run_id>/ without
    any network call (no key needed)."""
    conn.executescript(TABLES)
    base = service_url(settings, url)
    service = service_id(base)
    run_id = run_id or new_run_id()
    if not _KEY_CHARS.match(run_id) or len(run_id) > 150:
        raise ValueError(f"ungültige run_id (erlaubt: A-Z a-z 0-9 . _ : / -): {run_id}")
    upload = settings.db_service_upload_images if images is None else images
    books = kx.select_books(conn, asins, isbns, all_books, since)
    if limit:
        books = books[:limit]
    out = settings.path(settings.outputs_dir) / OUT_DIR / run_id.replace("/", "_").replace(":", "_")
    out.mkdir(parents=True, exist_ok=True)
    results: list[dict] = []
    client = None
    if books and not dry_run:
        client = make_client(settings, base, read_key(), transport)
    try:
        if client is not None:
            preflight(client, base)
        docs: list[tuple[str, dict]] = []
        if books:
            with tempfile.TemporaryDirectory(prefix="bild_send_db_") as tmp:
                kx.export_katalog(conn, settings, isbns=books, out_dir=tmp, archive=False)
                docs = [(f.stem, json.loads(f.read_text(encoding="utf-8")))
                        for f in sorted((Path(tmp) / "produkte").glob("*.json"))]
        cache: dict[str, tuple[str, str]] = {}
        bad_in_a_row = 0
        for isbn, doc in docs:
            r = _send_one(conn, settings, client, service, base, run_id, isbn, doc, cache, out, dry_run=dry_run,
                          wait=wait, upload=upload, force=force, save_json=save_json, sleep=sleep, clock=clock)
            results.append(r)
            bad_in_a_row = bad_in_a_row + 1 if r.get("no_answer") else 0
            if bad_in_a_row >= MAX_BAD_IN_A_ROW:
                raise ServiceError(f"der DB-Dienst hat bei {bad_in_a_row} Büchern hintereinander nicht geantwortet - "
                                   f"Lauf abgebrochen; später erneut senden (bereits Importiertes wird übersprungen)")
    finally:
        if client is not None:
            client.close()
        report = {"run_id": run_id, "service_url": base, "dry_run": dry_run, "created_at": now(),
                  "results": [{k: v for k, v in r.items() if k != "no_answer"} for r in results]}
        (out / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2, default=str) + "\n",
                                         encoding="utf-8")
    counts = Counter(r["status"] for r in results)
    imgs = Counter()
    for r in results:
        imgs.update({k: v for k, v in r["images"].items() if isinstance(v, int)})
    res = {"run_id": run_id, "service_url": base, "folder": str(out), "report_file": str(out / "report.json"),
           "books": len(results), "counts": dict(counts), "images": dict(imgs), "dry_run": dry_run, "results": results}
    res["summary_text"] = _summary(res)
    log.info("send-db: %d Buch/Bücher an %s -> %s", len(results), base, dict(counts))
    return res


def _send_one(conn, settings, client, service, base, run_id, isbn, doc, cache, out, *, dry_run, wait, upload, force,
              save_json, sleep, clock) -> dict:
    payload = to_delivery(doc)
    h = payload_hash(payload, upload)
    r: dict = {"isbn13": isbn, "asin": payload["product"].get("asin"), "run_id": run_id,
               "idempotency_key": f"bild_{run_id}_{isbn}", "payload_hash": h, "status": "", "sent_at": now(),
               "sources": len(payload["sources"]),
               "findings": sum(len(s.get("findings", [])) for s in payload["sources"]), "images": {}}
    errors, warnings = precheck(payload)
    if warnings:
        r["warnings"] = warnings
    if not force and not dry_run and _unchanged(conn, service, isbn, h):
        r["status"] = "UNCHANGED"                    # same data already imported: nothing sent
        return r
    if errors:
        r |= {"status": "LOCAL_INVALID", "errors": errors}
        if not dry_run:
            _record(conn, service, base, r)
        return r
    try:
        r["images"] = upload_images(client, settings, payload, cache, sleep, upload=upload, dry_run=dry_run)
        env = envelope(payload, run_id, now())
        body = json.dumps(env, ensure_ascii=False, separators=(",", ":"), default=str).encode("utf-8")
        r["bytes"] = len(body)
        if dry_run or save_json:
            (out / "lieferungen").mkdir(exist_ok=True)
            (out / "lieferungen" / f"{isbn}.json").write_text(json.dumps(env, ensure_ascii=False, indent=2,
                                                                         default=str) + "\n", encoding="utf-8")
        if len(body) > MAX_DELIVERY:
            r |= {"status": "TOO_LARGE", "errors": [f"Lieferung {len(body) / 1e6:.1f} MB > 25 MB"]}
        elif dry_run:
            r["status"] = "DRY_RUN"
            return r
        else:
            code, b = deliver(client, body, sleep)
            r |= {"http_status": code, "submission_id": b.get("submission_id"), "replay": bool(b.get("replay"))}
            if code in (200, 202):
                _apply_status(r, b | {"status": b.get("status") or "RECEIVED"})
                if wait and r["status"] in OPEN and r.get("submission_id"):
                    _apply_status(r, wait_for(client, r["submission_id"], settings.db_service_wait_s, sleep, clock))
            else:
                r |= {"status": {409: "CONFLICT", 413: "TOO_LARGE", 415: "WRONG_TYPE"}.get(code, "REJECTED"),
                      "errors": [b.get("_error") or f"HTTP {code}"], "finished_at": now()}
    except Transient as e:
        r |= {"status": "ERROR", "errors": [str(e)], "no_answer": True}
    except BookError as e:
        r |= {"status": "ERROR", "errors": [str(e)]}
    if dry_run:
        return r
    _record(conn, service, base, r)
    if r["status"] not in ("IMPORTED", "RECEIVED", "PROCESSING"):
        log.warning("send-db: %s -> %s %s%s", isbn, r["status"], r.get("submission_id") or "",
                    f" {r['errors']}" if r.get("errors") else "")
    return r


def refresh_open(conn: sqlite3.Connection, settings: Settings, url: str | None = None, transport=None,
                 sleep: Callable[[float], None] = time.sleep) -> dict:
    """Ask the service for the result of deliveries still RECEIVED/PROCESSING in the local log (send-db --check-open)."""
    conn.executescript(TABLES)
    base = service_url(settings, url)
    service = service_id(base)
    rows = conn.execute("SELECT delivery_id, isbn13, submission_id FROM db_service_deliveries WHERE service=? AND "
                        f"status IN ({','.join('?' * len(OPEN))}) AND submission_id IS NOT NULL",
                        (service, *OPEN)).fetchall()
    done: list[dict] = []
    if rows:
        with make_client(settings, base, read_key(), transport) as client:
            preflight(client, base)
            for did, isbn, sid in rows:
                info = wait_for(client, sid, 0, sleep)
                r = {"isbn13": isbn, "submission_id": sid, "status": "RECEIVED"}
                _apply_status(r, info)
                conn.execute("UPDATE db_service_deliveries SET status=?, summary_json=?, errors_json=?, finished_at=? "
                             "WHERE delivery_id=?",
                             (r["status"], json.dumps(r.get("processing_summary"), ensure_ascii=False, default=str)
                              if r.get("processing_summary") is not None else None,
                              json.dumps(r.get("errors"), ensure_ascii=False, default=str) if r.get("errors") else None,
                              r.get("finished_at"), did))
                done.append(r)
        conn.commit()
    counts = dict(Counter(r["status"] for r in done))
    text = (f"send-db --check-open  ->  {len(done)} offene Lieferung(en) an {base} abgefragt: "
            + (", ".join(f"{k} {v}" for k, v in sorted(counts.items())) or "keine offen"))
    return {"service_url": base, "checked": len(done), "counts": counts, "results": done, "summary_text": text}


def _summary(res: dict) -> str:
    c, im = res["counts"], res["images"]
    head = "send-db (Probelauf, nichts gesendet)" if res["dry_run"] else "send-db"
    lines = [f"{head}  ->  {res['books']} Buchausgabe(n), DB-Dienst {res['service_url']}   (Lauf {res['run_id']})", "",
             "Ergebnis      " + (", ".join(f"{k} {v}" for k, v in sorted(c.items())) or "keine Bücher ausgewählt")]
    if res["dry_run"]:
        lines.append(f"Bilder        {im.get('not_uploaded', 0)} freigegebene würden hochgeladen, "
                     f"{im.get('not_released', 0)} ohne Freigabe bleiben lokal")
    else:
        lines.append(f"Bilder        {im.get('uploaded', 0)} hochgeladen, {im.get('already_stored', 0)} schon im "
                     f"zentralen Speicher, {im.get('not_released', 0)} ohne Freigabe (bleiben lokal)"
                     + (f", {im.get('not_uploaded', 0)} nicht hochgeladen (--no-images)" if im.get("not_uploaded") else "")
                     + (f", {im.get('problem', 0)} mit Problem (siehe Bericht)" if im.get("problem") else ""))
    for r in res["results"][:25]:
        extra = r.get("submission_id") or ""
        if r.get("replay"):
            extra += " (schon empfangen)"
        if r.get("errors"):
            extra += "  " + str(r["errors"])[:160]
        lines.append(f"  {r['isbn13']}  {r['status']:<13} {extra}".rstrip())
    if len(res["results"]) > 25:
        lines.append(f"  ... {len(res['results']) - 25} weitere im Bericht")
    bad = sum(v for k, v in c.items() if k not in ("IMPORTED", "UNCHANGED", "DRY_RUN", "RECEIVED", "PROCESSING"))
    if bad:
        lines.append("Prüfen        PARTIAL: processing_summary.deferred_items; QUARANTINED: errors (Daten korrigieren, "
                     "neu senden); FAILED: dem Betreiber die submission_id melden")
    if c.get("RECEIVED") or c.get("PROCESSING"):
        lines.append("Offen         noch nicht importiert: später mit  send-db --check-open  nachfragen")
    lines.append(f"Bericht       {res['report_file']}")
    if res["dry_run"] or any(r.get("bytes") for r in res["results"]) and Path(res["folder"], "lieferungen").is_dir():
        lines.append(f"Lieferungen   {Path(res['folder']) / 'lieferungen'}  (je Buch <isbn13>.json, so wie gesendet)")
    return "\n".join(lines)
