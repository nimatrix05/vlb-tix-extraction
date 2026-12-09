"""REST API v1 (phase 1: facts and coverage in, facts out). OpenAPI docs at /docs."""
from __future__ import annotations

import datetime as dt
from collections import defaultdict
from contextlib import asynccontextmanager
from typing import Optional

from fastapi import Depends, FastAPI, HTTPException, Query, Request
import psycopg
from pydantic import ValidationError

from . import CONTRACT_VERSIONS, __version__, store
from .auth import Caller, lookup
from .config import Config
from .db import make_pool, migrate
from .models import BatchIn, BookIn, BooksIn, CoverageBatchIn, CoverageIn, ObservationIn


def create_app(config: Config | None = None, run_migrations: bool = True) -> FastAPI:
    cfg = config or Config.from_env()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        if run_migrations:
            migrate(cfg.database_url)
        app.state.pool = make_pool(cfg.database_url)
        yield
        app.state.pool.close()

    app = FastAPI(title="Gemeinsamer Faktenspeicher (Bild + Text)", version=__version__, lifespan=lifespan,
                  description="Fakten (Beobachtungen) und Abdeckung aus dem Bild- und dem Text-Workflow, gespeichert pro Buch "
                              "und DATUM (Momentaufnahme). Vertrag: obs-contract-v2.")

    def caller(request: Request) -> Caller:
        h = request.headers.get("authorization", "")
        if not h.lower().startswith("bearer "):
            raise HTTPException(401, "Bearer-Token fehlt")
        with request.app.state.pool.connection() as conn:
            c = lookup(conn, h[7:].strip())
        if c is None:
            raise HTTPException(401, "unbekanntes oder widerrufenes Token")
        return c

    def need(scope: str):
        def dep(c: Caller = Depends(caller)) -> Caller:
            if scope not in c.scopes and "admin" not in c.scopes:
                raise HTTPException(403, f"dem Token fehlt der Bereich {scope}")
            return c
        return dep

    def row_errors(e: ValidationError) -> str:
        return "; ".join(f"{'.'.join(str(x) for x in err['loc']) or 'row'}: {err['msg']}" for err in e.errors())[:500]

    def producer_of(c: Caller, sent: str | None) -> str:
        if not c.producer:
            raise ValueError("dieses Token darf keine Fakten schreiben")
        if sent and sent != c.producer:
            raise ValueError(f"Produzent {sent!r} passt nicht zum Produzenten des Tokens {c.producer!r}")
        return c.producer

    # ------------------------------------------------------------------------------------------- health
    @app.get("/v1/health", tags=["meta"])
    def health(request: Request):
        with request.app.state.pool.connection() as conn:
            conn.execute("SELECT 1")
            mig = [r["version"] for r in conn.execute("SELECT version FROM schema_migrations ORDER BY version")]
        return {"status": "ok", "version": __version__, "contracts": list(CONTRACT_VERSIONS), "migrations": mig}

    # ------------------------------------------------------------------------------------------- writes
    @app.put("/v1/books", tags=["write"])
    def put_books(body: BooksIn, request: Request, c: Caller = Depends(need("write:facts"))):
        if len(body.books) > cfg.max_batch:
            raise HTTPException(413, f"höchstens {cfg.max_batch} Bücher pro Aufruf")
        results, counts, merges = [], defaultdict(int), []
        with request.app.state.pool.connection() as conn:
            for i, raw in enumerate(body.books):
                try:
                    b = BookIn.model_validate(raw)
                    with conn.transaction():
                        bid = store.resolve_book(conn, b.isbn13, b.asin, merges)
                        store.upsert_book_meta(conn, bid, b)
                    results.append({"index": i, "status": "accepted", "book_id": bid})
                    counts["accepted"] += 1
                except ValidationError as e:
                    results.append({"index": i, "status": "rejected", "reason": row_errors(e)})
                    counts["rejected"] += 1
                except (ValueError, psycopg.Error) as e:
                    results.append({"index": i, "status": "rejected", "reason": str(e).splitlines()[0][:500]})
                    counts["rejected"] += 1
            store.audit(conn, c.name, "PUT /v1/books", counts, {"merges": merges} if merges else None)
        return {**{k: counts[k] for k in ("accepted", "rejected")}, "results": results}

    @app.post("/v1/observations:batch", tags=["write"])
    def post_observations(body: BatchIn, request: Request, c: Caller = Depends(need("write:facts"))):
        if len(body.observations) > cfg.max_batch:
            raise HTTPException(413, f"höchstens {cfg.max_batch} Beobachtungen pro Aufruf")
        results, counts, merges = [], defaultdict(int), []
        books: dict[tuple, int] = {}
        snaps: dict[tuple, int] = {}
        n_merges = 0
        with request.app.state.pool.connection() as conn:
            for i, raw in enumerate(body.observations):
                try:
                    o = ObservationIn.model_validate(raw)
                    prod = producer_of(c, o.producer)
                    with conn.transaction():               # savepoint: a failing row never undoes the others
                        key = (o.isbn13, o.asin)
                        if key not in books:
                            books[key] = store.resolve_book(conn, o.isbn13, o.asin, merges)
                        sk = (books[key], prod, o.snapshot_date)
                        if sk not in snaps:
                            snaps[sk] = store.snapshot(conn, books[key], prod, o.snapshot_date)
                        oid = store.insert_observation(conn, o, prod, c.name, books[key], snaps[sk])
                    if oid is None:
                        results.append({"index": i, "status": "duplicate"})
                        counts["duplicate"] += 1
                    else:
                        results.append({"index": i, "status": "accepted", "observation_id": oid})
                        counts["accepted"] += 1
                except ValidationError as e:
                    results.append({"index": i, "status": "rejected", "reason": row_errors(e)})
                    counts["rejected"] += 1
                except (ValueError, psycopg.Error) as e:
                    results.append({"index": i, "status": "rejected", "reason": str(e).splitlines()[0][:500]})
                    counts["rejected"] += 1
                if len(merges) != n_merges:              # a merge changes book ids: forget the cache
                    books.clear(), snaps.clear()
                    n_merges = len(merges)
            store.audit(conn, c.name, "POST /v1/observations:batch", counts, {"merges": merges} if merges else None)
        return {**{k: counts[k] for k in ("accepted", "duplicate", "rejected")}, "results": results}

    @app.put("/v1/coverage", tags=["write"])
    def put_coverage(body: CoverageBatchIn, request: Request, c: Caller = Depends(need("write:facts"))):
        if len(body.coverage) > cfg.max_batch:
            raise HTTPException(413, f"höchstens {cfg.max_batch} Abdeckungseinträge pro Aufruf")
        results, counts = [], defaultdict(int)
        with request.app.state.pool.connection() as conn:
            for i, raw in enumerate(body.coverage):
                try:
                    cv = CoverageIn.model_validate(raw)
                    prod = producer_of(c, cv.producer)
                    with conn.transaction():
                        bid = store.resolve_book(conn, cv.isbn13, cv.asin)
                        sid = store.snapshot(conn, bid, prod, cv.snapshot_date)
                        store.upsert_coverage(conn, cv, sid, c.name)
                    results.append({"index": i, "status": "accepted", "snapshot_id": sid})
                    counts["accepted"] += 1
                except ValidationError as e:
                    results.append({"index": i, "status": "rejected", "reason": row_errors(e)})
                    counts["rejected"] += 1
                except (ValueError, psycopg.Error) as e:
                    results.append({"index": i, "status": "rejected", "reason": str(e).splitlines()[0][:500]})
                    counts["rejected"] += 1
            store.audit(conn, c.name, "PUT /v1/coverage", counts)
        return {**{k: counts[k] for k in ("accepted", "rejected")}, "results": results}

    # ------------------------------------------------------------------------------------------- reads
    @app.get("/v1/observations", tags=["read"])
    def get_observations(request: Request, c: Caller = Depends(need("read")),
                         asin: Optional[str] = None, isbn13: Optional[str] = None, attribute: Optional[str] = None,
                         producer: Optional[str] = None, method: Optional[str] = None,
                         method_version: Optional[str] = None, date_from: Optional[dt.date] = None,
                         date_to: Optional[dt.date] = None, received_since: Optional[dt.datetime] = None,
                         cursor: int = 0, limit: int = Query(500, ge=1)):
        limit = min(limit, cfg.max_page)
        where, args = ["o.observation_id > %s"], [cursor]
        with request.app.state.pool.connection() as conn:
            if asin or isbn13:
                b = store.find_book(conn, isbn13 or asin)
                if b is None:
                    return {"observations": [], "next_cursor": None}
                where.append("o.book_id = %s"), args.append(b["book_id"])
            for col, val in (("o.attribute", attribute), ("o.producer", producer), ("o.method", method),
                             ("o.method_version", method_version)):
                if val:
                    where.append(f"{col} = %s"), args.append(val)
            if date_from:
                where.append("s.snapshot_date >= %s"), args.append(date_from)
            if date_to:
                where.append("s.snapshot_date <= %s"), args.append(date_to)
            if received_since:
                where.append("o.received_at >= %s"), args.append(received_since)
            rows = conn.execute(
                f"SELECT {store.OBS_COLUMNS} FROM observations o JOIN snapshots s ON s.snapshot_id=o.snapshot_id "
                f"JOIN books b ON b.book_id=o.book_id WHERE {' AND '.join(where)} ORDER BY o.observation_id LIMIT %s",
                (*args, limit)).fetchall()
        return {"observations": [store.jsonable(r) for r in rows],
                "next_cursor": rows[-1]["observation_id"] if len(rows) == limit else None}

    @app.get("/v1/snapshots", tags=["read"])
    def get_snapshots(request: Request, c: Caller = Depends(need("read")), asin: Optional[str] = None,
                      isbn13: Optional[str] = None, producer: Optional[str] = None,
                      date_from: Optional[dt.date] = None, date_to: Optional[dt.date] = None,
                      cursor: int = 0, limit: int = Query(500, ge=1)):
        limit = min(limit, cfg.max_page)
        where, args = ["s.snapshot_id > %s"], [cursor]
        with request.app.state.pool.connection() as conn:
            if asin or isbn13:
                b = store.find_book(conn, isbn13 or asin)
                if b is None:
                    return {"snapshots": [], "next_cursor": None}
                where.append("s.book_id = %s"), args.append(b["book_id"])
            if producer:
                where.append("s.producer = %s"), args.append(producer)
            if date_from:
                where.append("s.snapshot_date >= %s"), args.append(date_from)
            if date_to:
                where.append("s.snapshot_date <= %s"), args.append(date_to)
            rows = conn.execute(
                "SELECT s.snapshot_id, b.isbn13, b.asin, s.producer, s.snapshot_date, s.first_received_at, "
                "s.last_received_at, (SELECT COUNT(*) FROM observations o WHERE o.snapshot_id=s.snapshot_id) AS facts, "
                "cv.sections, cv.items_total, cv.items_read, cv.gemini_mode, cv.versions "
                "FROM snapshots s JOIN books b ON b.book_id=s.book_id LEFT JOIN coverage cv ON cv.snapshot_id=s.snapshot_id "
                f"WHERE {' AND '.join(where)} ORDER BY s.snapshot_id LIMIT %s", (*args, limit)).fetchall()
        return {"snapshots": [store.jsonable(r) for r in rows],
                "next_cursor": rows[-1]["snapshot_id"] if len(rows) == limit else None}

    @app.get("/v1/books/{key}/evidence", tags=["read"])
    def evidence(key: str, request: Request, c: Caller = Depends(need("read")), date: Optional[dt.date] = None):
        """All facts about one book (ISBN-13 or ASIN) that were visible by DATE, plus each producer's latest coverage."""
        day = date or dt.date.today()
        with request.app.state.pool.connection() as conn:
            b = store.find_book(conn, key)
            if b is None:
                raise HTTPException(404, f"kein Buch {key}")
            facts = conn.execute(
                f"SELECT {store.OBS_COLUMNS} FROM observations o JOIN snapshots s ON s.snapshot_id=o.snapshot_id "
                "JOIN books b ON b.book_id=o.book_id WHERE o.book_id=%s AND s.snapshot_date <= %s "
                "AND (o.available_at IS NULL OR o.available_at <= %s) AND o.review_status <> 'rejected' "
                "ORDER BY o.attribute, s.snapshot_date, o.observation_id", (b["book_id"], day, day)).fetchall()
            cov = conn.execute(
                "SELECT DISTINCT ON (s.producer) s.producer, s.snapshot_date, cv.sections, cv.items_total, "
                "cv.items_read, cv.gemini_mode, cv.versions FROM snapshots s JOIN coverage cv ON "
                "cv.snapshot_id=s.snapshot_id WHERE s.book_id=%s AND s.snapshot_date <= %s "
                "ORDER BY s.producer, s.snapshot_date DESC", (b["book_id"], day)).fetchall()
        grouped: dict[str, list] = defaultdict(list)
        for f in facts:
            grouped[f["attribute"]].append(store.jsonable(f))
        return {"book": store.jsonable(b), "date": day.isoformat(), "coverage": [store.jsonable(r) for r in cov],
                "facts": grouped}

    @app.get("/v1/attributes", tags=["read"])
    def attributes(request: Request, c: Caller = Depends(need("read")), producer: Optional[str] = None,
                   top: int = Query(10, ge=1, le=50)):
        """Catalog of every fact type: counts, books, producers, methods, reference levels, top values, date range."""
        where, args = ("WHERE o.producer = %s", [producer]) if producer else ("", [])
        with request.app.state.pool.connection() as conn:
            rows = conn.execute(
                "SELECT o.attribute, COUNT(*) AS facts, COUNT(DISTINCT o.book_id) AS books, "
                "array_agg(DISTINCT o.producer) AS producers, array_agg(DISTINCT o.method) AS methods, "
                "MIN(s.snapshot_date) AS first_date, MAX(s.snapshot_date) AS last_date FROM observations o "
                f"JOIN snapshots s ON s.snapshot_id=o.snapshot_id {where} GROUP BY o.attribute ORDER BY facts DESC",
                args).fetchall()
            refs = conn.execute(f"SELECT attribute, COALESCE(reference_level, '-') AS level, COUNT(*) AS n "
                                f"FROM observations o {where} GROUP BY 1, 2", args).fetchall()
            vals = conn.execute(
                "SELECT attribute, value, n FROM (SELECT attribute, value, COUNT(*) AS n, ROW_NUMBER() OVER "
                f"(PARTITION BY attribute ORDER BY COUNT(*) DESC) AS rk FROM observations o {where} "
                "GROUP BY attribute, value) t WHERE rk <= %s", (*args, top)).fetchall()
        rl, tv = defaultdict(dict), defaultdict(list)
        for r in refs:
            rl[r["attribute"]][r["level"]] = r["n"]
        for v in vals:
            tv[v["attribute"]].append({"value": v["value"], "count": v["n"]})
        return {"attributes": [store.jsonable(r) | {"reference_levels": rl[r["attribute"]],
                                                    "top_values": tv[r["attribute"]]} for r in rows]}

    return app
