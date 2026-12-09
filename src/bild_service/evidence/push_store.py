"""push-observations: send this workflow's facts, coverage and book ids to the shared fact store (REST API).

Each fact goes under a snapshot = book (ISBN-13 + ASIN) x capture DATE:
  * image facts -> the first capture in which that image was seen (the day it was visible on VLB-TIX)
  * page facts  -> their own capture
A re-extraction (new word list, new Gemini prompt) therefore lands on the ORIGINAL date; a new capture on a new date.

Only facts not yet accepted by that store are sent, so it can run after every extraction. The token comes only from
the environment variable FEATURE_STORE_TOKEN; nothing secret is written to disk or logs.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import sqlite3
import time
from collections import Counter
from urllib.parse import urlsplit

import httpx

from ..config import Settings
from ..db import now
from ..util import log, write_csv

TOKEN_ENV = "FEATURE_STORE_TOKEN"
CONTRACT = "obs-contract-v2"

TABLES = """
CREATE TABLE IF NOT EXISTS store_push_facts (
    store TEXT NOT NULL, observation_id INTEGER NOT NULL, status TEXT NOT NULL, store_id INTEGER, reason TEXT,
    pushed_at TEXT NOT NULL, PRIMARY KEY (store, observation_id));
CREATE TABLE IF NOT EXISTS store_push_coverage (
    store TEXT NOT NULL, isbn13 TEXT NOT NULL, snapshot_date TEXT NOT NULL, payload_hash TEXT NOT NULL,
    pushed_at TEXT NOT NULL, PRIMARY KEY (store, isbn13, snapshot_date));
CREATE TABLE IF NOT EXISTS store_push_books (
    store TEXT NOT NULL, isbn13 TEXT NOT NULL, payload_hash TEXT NOT NULL, pushed_at TEXT NOT NULL,
    PRIMARY KEY (store, isbn13));
"""


class StoreError(RuntimeError):
    pass


def store_id(url: str) -> str:
    return hashlib.sha256(url.rstrip("/").lower().encode()).hexdigest()[:16]


LOCAL_HOSTS = ("127.0.0.1", "localhost", "::1")


def check_url(settings: Settings, override: str | None = None) -> str:
    url = (override or settings.feature_store_url or "").strip().rstrip("/")
    if not url:
        raise StoreError("feature_store_url in config.json setzen, z. B. \"http://<teammate-pc>:8000\"")
    p = urlsplit(url)
    if p.username or p.password or p.query:
        raise StoreError("feature_store_url darf weder Benutzer, Passwort noch Query enthalten (das Token gehört in "
                         f"{TOKEN_ENV})")
    if p.scheme == "http" and not settings.feature_store_allow_http and p.hostname not in LOCAL_HOSTS:
        raise StoreError("feature_store_url nutzt http: nur im Firmennetz erlaubt, mit "
                         "\"feature_store_allow_http\": true in config.json; sonst https verwenden")
    if p.scheme not in ("http", "https") or not p.hostname:
        raise StoreError(f"keine brauchbare Speicheradresse: {url}")
    return url


def read_token() -> str:
    """The store token from the environment only; checked so a copy/paste slip gives a clear message."""
    token = os.environ.get(TOKEN_ENV, "").strip().strip('"')
    if not token:
        raise StoreError(f"die Umgebungsvariable {TOKEN_ENV} setzen (das Token, das Ihr Teammitglied für Sie erstellt hat)")
    if any(ch.isspace() for ch in token) or not token.isascii():
        raise StoreError(f"{TOKEN_ENV} enthält Leerzeichen, Zeilenumbrüche oder Sonderzeichen - nur das Token kopieren "
                         "(es beginnt mit fs_)")
    return token


def _hash(obj) -> str:
    return hashlib.sha256(json.dumps(obj, sort_keys=True, ensure_ascii=False, default=str).encode()).hexdigest()


def _iso_date(s: str | None) -> str | None:
    if not s:
        return None
    s = s.strip()
    for fmt in ("%d.%m.%Y", "%Y-%m-%d"):
        try:
            return dt.datetime.strptime(s[:10], fmt).date().isoformat()
        except ValueError:
            continue
    return None


def _family(method_version: str) -> str:
    """'gemini-3.5-flash-lite|obs-v3' -> 'obs', 'lex-v2|ocr-v1' -> 'lex', 'pages-v1' -> 'pages'."""
    parts = (method_version or "").split("|")
    token = parts[0] if parts[0].startswith("lex") else parts[-1]
    return token.split("-v")[0]


def latest_versions(conn: sqlite3.Connection, methods: list[str]) -> set[tuple]:
    """(isbn13, image or page, method, version) of the NEWEST version per source and prompt family, so a test run
    with an old prompt or an old word list is not sent next to the current one."""
    q = ",".join("?" * len(methods))
    best: dict[tuple, tuple] = {}
    for isbn, img, method, mv, ts in conn.execute(
            f"SELECT isbn13, COALESCE(image_id, ''), extraction_method, method_version, MAX(created_at) FROM observations "
            f"WHERE extraction_method IN ({q}) GROUP BY 1, 2, 3, 4", methods):
        k = (isbn, img, method, _family(mv))
        if k not in best or ts > best[k][1]:
            best[k] = (mv, ts)
    return {(k[0], k[1], k[2], v[0]) for k, v in best.items()}


# ------------------------------------------------------------------------------------------------ selection
def _captures(conn: sqlite3.Connection):
    by_id, by_image, by_book = {}, {}, {}
    for r in conn.execute("SELECT capture_id, isbn13, captured_at, capture_date FROM captures ORDER BY captured_at"):
        by_id[r[0]] = (r[3], r[2], None)
        by_book.setdefault(r[1], (r[3], r[2], None))
    for r in conn.execute("SELECT ci.isbn13, ci.image_id, c.capture_date, c.captured_at, ci.section FROM capture_images ci "
                          "JOIN captures c ON c.capture_id=ci.capture_id ORDER BY c.captured_at"):
        by_image.setdefault((r[0], r[1]), (r[2], r[3], r[4]))
    return by_id, by_image, by_book


def select_facts(conn: sqlite3.Connection, settings: Settings, store: str, retry_rejected: bool = False):
    """Facts to send + counts of what was left out and why."""
    conn.executescript(TABLES)
    methods = settings.feature_store_methods
    skip_attr = set(settings.feature_store_skip_attributes)
    latest = latest_versions(conn, methods) if settings.feature_store_current_versions_only else None
    done = ("accepted", "duplicate") if retry_rejected else ("accepted", "duplicate", "rejected")
    by_id, by_image, by_book = _captures(conn)
    q = ",".join("?" * len(methods))
    rows = conn.execute(
        f"SELECT o.*, b.asin AS book_asin FROM observations o JOIN books b ON b.isbn13=o.isbn13 "
        f"WHERE o.extraction_method IN ({q}) "
        f"AND NOT EXISTS (SELECT 1 FROM store_push_facts p WHERE p.store=? AND p.observation_id=o.observation_id "
        f"AND p.status IN ({','.join('?' * len(done))})) ORDER BY o.observation_id",
        (*methods, store, *done)).fetchall()
    out, skipped = [], Counter()
    for o in rows:
        if o["attribute"] in skip_attr:
            skipped["process_marker"] += 1
            continue
        if latest is not None and (o["isbn13"], o["image_id"] or "", o["extraction_method"],
                                   o["method_version"]) not in latest:
            skipped["older_version"] += 1
            continue
        if o["value_json"] in (None, "null"):
            skipped["empty_value"] += 1
            continue
        cap = (by_id.get(o["capture_id"]) if o["capture_id"] else None) or \
            (by_image.get((o["isbn13"], o["image_id"])) if o["image_id"] else None) or by_book.get(o["isbn13"])
        if cap is None:
            skipped["no_capture"] += 1
            continue
        out.append((o["observation_id"], to_contract(o, cap, settings.feature_store_producer)))
    return out, skipped


def to_contract(o: sqlite3.Row, cap: tuple, producer: str) -> dict:
    day, captured_at, section = cap
    try:
        ev = json.loads(o["evidence_json"] or "{}")
    except ValueError:
        ev = {}
    src = o["source_id"] or (f"{o['isbn13']}_{o['image_id']}" if o["image_id"] else f"{o['isbn13']}_page_{day}")
    return {"producer": producer, "isbn13": o["isbn13"], "asin": o["book_asin"] or None,
            "source_type": o["source_type"] or ("vlbtix_image" if o["image_id"] else "vlbtix_structured_field"),
            "source_id": src, "source_url": o["source_url"],
            "section": section or (ev.get("section") if isinstance(ev, dict) else None),
            "snapshot_date": day, "collected_at": o["collected_at"] or captured_at,
            "available_at": _iso_date(o["source_available_at"]), "attribute": o["attribute"],
            "value": json.loads(o["value_json"]), "evidence_text": o["raw_text"],
            "reference_level": o["reference_level"], "method": o["extraction_method"],
            "method_version": o["method_version"], "ambiguity": o["ambiguity"],
            "review_status": o["review_status"] or "candidate", "extracted_at": o["created_at"],
            "schema_version": CONTRACT}


def build_coverage(conn: sqlite3.Connection, settings: Settings, isbns: set[str] | None = None,
                   with_capture_id: bool = False) -> list[dict]:
    """Per capture: each page section with its images read completely / partly / not at all.
    `isbns` limits it to these books; `with_capture_id` adds the capture's id (catalogue JSON export)."""
    from .observations import load_lexicon, not_section_names
    from .relevance import load_policy
    not_sections = not_section_names(conn)       # preview / other product names are not sections (pages-v2)
    versions = {"ocr": settings.ocr_params_version, "lexicon": load_lexicon(settings).version,
                "filter": load_policy(settings)["version"], "prompt": settings.gemini_prompt_version}
    read = {r[0] for r in conn.execute("SELECT DISTINCT sha256 FROM ocr_results WHERE status='completed' AND "
                                       "params_version=?", (settings.ocr_params_version,))}
    asked = {(r[0], r[1]) for r in conn.execute("SELECT DISTINCT isbn13, image_id FROM observations WHERE "
                                               "extraction_method='gemini' AND image_id IS NOT NULL")}
    asin = {r[0]: r[1] for r in conn.execute("SELECT isbn13, asin FROM books")}
    out = []
    for cap in conn.execute("SELECT capture_id, isbn13, capture_date, sections_json FROM captures ORDER BY capture_id"):
        if isbns is not None and cap[1] not in isbns:
            continue
        per: dict[str, list[int]] = {}
        n_gemini = 0
        for sha, sec, img in conn.execute("SELECT sha256, section, image_id FROM capture_images WHERE capture_id=?",
                                          (cap[0],)):
            n = per.setdefault(sec or "(none)", [0, 0])
            n[0] += 1
            n[1] += sha in read
            n_gemini += (cap[1], img) in asked
        try:
            seen = json.loads(cap[3] or "[]")
        except ValueError:
            seen = []
        skip = not_sections.get(cap[1], set())
        sections = {s: "complete" for s in seen if s and s.strip()[:60].lower() not in skip}   # on the page
        for s, (total, ok) in per.items():
            sections[s] = "complete" if ok == total else ("failed" if ok == 0 else "partial")
        out.append({"producer": settings.feature_store_producer, "isbn13": cap[1], "asin": asin.get(cap[1]),
                    "snapshot_date": cap[2], "sections": sections,
                    "items_total": sum(v[0] for v in per.values()), "items_read": sum(v[1] for v in per.values()),
                    "gemini_mode": settings.gemini_mode if n_gemini else "not_run",
                    "versions": versions | {"gemini_images": str(n_gemini)},
                    **({"capture_id": cap[0]} if with_capture_id else {})})
    return out


def build_books(conn: sqlite3.Connection, isbns: set[str]) -> list[dict]:
    from ..sources.vlbtix_playwright import is_card_badge, looks_like_ui_text
    rel = {r[0]: r[1] for r in conn.execute("SELECT isbn13, release_date FROM book_vlbtix_info")}
    out = []
    for r in conn.execute("SELECT isbn13, asin, title, author, publisher, publication_date FROM books"):
        if r[0] in isbns:
            title = None if looks_like_ui_text(r[2]) or is_card_badge(r[2]) else r[2]   # never page text as title
            out.append({"isbn13": r[0], "asin": r[1], "title": title, "author": r[3], "publisher": r[4],
                        "release_date": _iso_date(rel.get(r[0])) or _iso_date(r[5])})
    return out


# ------------------------------------------------------------------------------------------------ http
def _call(client: httpx.Client, method: str, path: str, body: dict, headers: dict, tries: int = 4,
          sleep=time.sleep) -> dict:
    for attempt in range(tries):
        try:
            r = client.request(method, path, json=body, headers=headers)
        except httpx.LocalProtocolError as e:
            raise StoreError(f"Anfrage konnte nicht erstellt werden ({e}) - prüfen Sie {TOKEN_ENV} und feature_store_url")
        except httpx.TransportError as e:
            if attempt == tries - 1:
                raise StoreError(f"Speicher nicht erreichbar ({type(e).__name__}) - läuft er und stimmt die Adresse?")
            sleep(2 ** attempt)
            continue
        if r.status_code in (401, 403):
            raise StoreError(f"Speicher hat das Token abgelehnt ({r.status_code}): {r.text[:200]}. Prüfen Sie {TOKEN_ENV}.")
        if r.status_code == 429 or r.status_code >= 500:
            if attempt == tries - 1:
                raise StoreError(f"Speicherfehler {r.status_code}: {r.text[:200]}")
            sleep(2 ** attempt)
            continue
        if r.status_code >= 400:
            raise StoreError(f"Speicher hat die Anfrage abgelehnt {r.status_code}: {r.text[:300]}")
        return r.json()
    raise StoreError("Speicher nicht erreichbar")


def _batches(items: list, size: int):
    for i in range(0, len(items), size):
        yield items[i:i + size]


# ------------------------------------------------------------------------------------------------ main
def forget_store(conn: sqlite3.Connection, store: str) -> int:
    """Delete this workflow's 'already sent' records for one store (e.g. after serve-local --reset), so everything
    is sent again. Safe: the store keeps a fact only once, so re-sent facts come back as duplicates."""
    conn.executescript(TABLES)
    n = conn.execute("DELETE FROM store_push_facts WHERE store=?", (store,)).rowcount
    conn.execute("DELETE FROM store_push_coverage WHERE store=?", (store,))
    conn.execute("DELETE FROM store_push_books WHERE store=?", (store,))
    conn.commit()
    return n


def push(conn: sqlite3.Connection, settings: Settings, client: httpx.Client | None = None, dry_run: bool = False,
         limit: int | None = None, retry_rejected: bool = False, to_file: bool = False, sleep=None,
         url: str | None = None, resend_all: bool = False) -> dict:
    """`url` overrides feature_store_url, e.g. http://127.0.0.1:8000 for the local test store (serve-local).
    `resend_all`: forget what was sent to this store first (after the store was emptied)."""
    sleep = sleep or time.sleep
    conn.executescript(TABLES)
    from .observations import fill_image_context
    fill_image_context(conn)         # Gemini facts get the image's URL and download time, like the OCR facts
    target = url
    url = "file" if to_file else (target or settings.feature_store_url or "").rstrip("/")
    if not dry_run and not to_file:
        url = check_url(settings, target)
    store = store_id(url or "none")
    forgotten = forget_store(conn, store) if resend_all and not dry_run and not to_file else 0
    facts, skipped = select_facts(conn, settings, store, retry_rejected)
    if limit:
        facts = facts[:limit]
    isbns = {f["isbn13"] for _, f in facts} | {r[0] for r in conn.execute("SELECT isbn13 FROM captures")}
    books = [b for b in build_books(conn, isbns) if conn.execute(
        "SELECT 1 FROM store_push_books WHERE store=? AND isbn13=? AND payload_hash=?",
        (store, b["isbn13"], _hash(b))).fetchone() is None]
    coverage = [c for c in build_coverage(conn, settings) if conn.execute(
        "SELECT 1 FROM store_push_coverage WHERE store=? AND isbn13=? AND snapshot_date=? AND payload_hash=?",
        (store, c["isbn13"], c["snapshot_date"], _hash(c))).fetchone() is None]
    rep: dict = {"store": url or "(not set)", "facts_to_send": len(facts), "left_out": dict(skipped),
                 "by_method": dict(Counter(f["method"] for _, f in facts)),
                 "snapshots": len({(f["isbn13"], f["snapshot_date"]) for _, f in facts}),
                 "books_to_send": len(books), "coverage_to_send": len(coverage),
                 **({"sent_records_forgotten": forgotten} if resend_all else {})}
    if dry_run:
        rep["sample"] = facts[0][1] if facts else None
        rep["message"] = "dry run - nothing sent"
        return rep
    if to_file:
        out = settings.path(settings.outputs_dir) / "store_push"
        out.mkdir(parents=True, exist_ok=True)
        stamp = now()[:10]
        paths = {}
        for name, items in (("books", books), ("observations", [f for _, f in facts]), ("coverage", coverage)):
            p = out / f"{name}_{stamp}.jsonl"
            p.write_text("".join(json.dumps(x, ensure_ascii=False) + "\n" for x in items), encoding="utf-8")
            paths[name] = str(p)
        rep["files"] = paths
        return rep
    token = read_token()
    headers = {"Authorization": f"Bearer {token}"}
    own = client is None
    client = client or httpx.Client(base_url=url, timeout=settings.feature_store_timeout_s)
    size = max(1, min(settings.feature_store_batch_size, 1000))
    counts: Counter = Counter()
    rejected: list[tuple] = []
    try:
        ok_isbns = set()
        for batch in _batches(books, size):
            r = _call(client, "PUT", "/v1/books", {"books": batch}, headers, sleep=sleep)
            for res in r["results"]:
                b = batch[res["index"]]
                if res["status"] == "accepted":
                    ok_isbns.add(b["isbn13"])
                    conn.execute("INSERT OR REPLACE INTO store_push_books VALUES (?,?,?,?)",
                                 (store, b["isbn13"], _hash(b), now()))
                else:
                    rejected.append(("book", b["isbn13"], "", res.get("reason", "")))
            counts["books_accepted"] += r.get("accepted", 0)
            conn.commit()
        for n, batch in enumerate(_batches(facts, size), 1):
            r = _call(client, "POST", "/v1/observations:batch", {"observations": [f for _, f in batch]}, headers,
                      sleep=sleep)
            ts = now()
            for res in r["results"]:
                oid, f = batch[res["index"]]
                conn.execute("INSERT OR REPLACE INTO store_push_facts VALUES (?,?,?,?,?,?)",
                             (store, oid, res["status"], res.get("observation_id"), res.get("reason"), ts))
                counts[f"facts_{res['status']}"] += 1
                if res["status"] == "rejected":
                    rejected.append(("fact", f["isbn13"], f"{f['attribute']}={f['value']!r}"[:120],
                                     res.get("reason", "")))
            conn.commit()
            if n % 10 == 0:
                log.info("%d/%d Fakten gesendet", min(n * size, len(facts)), len(facts))
        for batch in _batches(coverage, size):
            r = _call(client, "PUT", "/v1/coverage", {"coverage": batch}, headers, sleep=sleep)
            for res in r["results"]:
                cv = batch[res["index"]]
                if res["status"] == "accepted":
                    conn.execute("INSERT OR REPLACE INTO store_push_coverage VALUES (?,?,?,?,?)",
                                 (store, cv["isbn13"], cv["snapshot_date"], _hash(cv), now()))
                else:
                    rejected.append(("coverage", cv["isbn13"], cv["snapshot_date"], res.get("reason", "")))
            counts["coverage_accepted"] += r.get("accepted", 0)
            conn.commit()
    finally:
        if own:
            client.close()
    rep.update(dict(counts))
    if rejected:
        p = settings.path(settings.outputs_dir) / f"store_push_rejected_{now()[:10]}.csv"
        write_csv(p, ["kind", "isbn13", "what", "reason"], rejected)
        rep["rejected_file"] = str(p)
    return rep
