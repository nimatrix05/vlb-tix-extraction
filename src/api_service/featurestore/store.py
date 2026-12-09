"""Core logic: resolve books (ISBN and/or ASIN, linking the ASIN later), snapshots, append-only facts, coverage, reads."""
from __future__ import annotations

import datetime as dt
import hashlib
import json
from typing import Any

from psycopg import Connection
from psycopg.types.json import Jsonb


class BookConflict(ValueError):
    """ISBN and ASIN point to two different books that cannot be merged safely."""


def _h(parts: list[Any]) -> str:
    return hashlib.sha256(json.dumps(parts, ensure_ascii=False, sort_keys=True, default=str).encode()).hexdigest()


def norm_value(v: Any) -> str:
    if isinstance(v, str):
        return " ".join(v.lower().split())
    return json.dumps(v, ensure_ascii=False, sort_keys=True)


def obs_key(producer: str, o) -> str:
    """Identity of a fact: the producer's source + what was read from it. Independent of book ids (merge-safe)."""
    return _h([producer, o.source_id, str(o.snapshot_date), o.attribute, norm_value(o.value), o.reference_level,
               o.method_version, (o.evidence_text or "").strip()])


def logical_key(o) -> str:
    return _h([o.attribute, norm_value(o.value), o.reference_level or ""])


# ----------------------------------------------------------------------------------------------- books
def resolve_book(conn: Connection, isbn13: str | None, asin: str | None, audit: list | None = None) -> int:
    """Find or create the book; fill a missing ISBN/ASIN; merge two rows that turn out to be one book."""
    bi = conn.execute("SELECT * FROM books WHERE isbn13=%s FOR UPDATE", (isbn13,)).fetchone() if isbn13 else None
    ba = conn.execute("SELECT * FROM books WHERE asin=%s FOR UPDATE", (asin,)).fetchone() if asin else None
    if bi and ba and bi["book_id"] != ba["book_id"]:
        if bi["asin"] is None and ba["isbn13"] is None:
            _merge(conn, ba["book_id"], bi["book_id"])
            conn.execute("UPDATE books SET asin=%s, updated_at=now() WHERE book_id=%s", (asin, bi["book_id"]))
            if audit is not None:
                audit.append({"merged_book": ba["book_id"], "into": bi["book_id"], "isbn13": isbn13, "asin": asin})
            return bi["book_id"]
        raise BookConflict(f"ISBN {isbn13} and ASIN {asin} belong to two different books")
    b = bi or ba
    if b is None:
        r = conn.execute("INSERT INTO books(isbn13, asin) VALUES (%s, %s) ON CONFLICT DO NOTHING RETURNING book_id",
                         (isbn13, asin)).fetchone()
        if r is None:                       # created by a parallel call a moment ago: look again
            return resolve_book(conn, isbn13, asin, audit)
        return r["book_id"]
    if asin and b["asin"] and b["asin"] != asin:
        raise BookConflict(f"ISBN {isbn13} ist mit ASIN {b['asin']} gespeichert, nicht mit {asin}")
    if isbn13 and b["isbn13"] and b["isbn13"] != isbn13:
        raise BookConflict(f"ASIN {asin} ist mit ISBN {b['isbn13']} gespeichert, nicht mit {isbn13}")
    if (asin and not b["asin"]) or (isbn13 and not b["isbn13"]):
        conn.execute("UPDATE books SET asin=COALESCE(asin, %s), isbn13=COALESCE(isbn13, %s), updated_at=now() "
                     "WHERE book_id=%s", (asin, isbn13, b["book_id"]))
    return b["book_id"]


def _merge(conn: Connection, src: int, dst: int) -> None:
    for s in conn.execute("SELECT * FROM snapshots WHERE book_id=%s", (src,)).fetchall():
        t = conn.execute("SELECT snapshot_id FROM snapshots WHERE book_id=%s AND producer=%s AND snapshot_date=%s",
                         (dst, s["producer"], s["snapshot_date"])).fetchone()
        if t is None:
            conn.execute("UPDATE snapshots SET book_id=%s WHERE snapshot_id=%s", (dst, s["snapshot_id"]))
            continue
        conn.execute("UPDATE observations SET snapshot_id=%s WHERE snapshot_id=%s", (t["snapshot_id"], s["snapshot_id"]))
        cs = conn.execute("SELECT updated_at FROM coverage WHERE snapshot_id=%s", (s["snapshot_id"],)).fetchone()
        ct = conn.execute("SELECT updated_at FROM coverage WHERE snapshot_id=%s", (t["snapshot_id"],)).fetchone()
        if cs and (ct is None or cs["updated_at"] > ct["updated_at"]):
            conn.execute("DELETE FROM coverage WHERE snapshot_id=%s", (t["snapshot_id"],))
            conn.execute("UPDATE coverage SET snapshot_id=%s WHERE snapshot_id=%s", (t["snapshot_id"], s["snapshot_id"]))
        else:
            conn.execute("DELETE FROM coverage WHERE snapshot_id=%s", (s["snapshot_id"],))
        conn.execute("DELETE FROM snapshots WHERE snapshot_id=%s", (s["snapshot_id"],))
    conn.execute("UPDATE observations SET book_id=%s WHERE book_id=%s", (dst, src))
    conn.execute("UPDATE books d SET title=COALESCE(d.title, s.title), author=COALESCE(d.author, s.author), "
                 "publisher=COALESCE(d.publisher, s.publisher), release_date=COALESCE(d.release_date, s.release_date) "
                 "FROM books s WHERE d.book_id=%s AND s.book_id=%s", (dst, src))
    conn.execute("DELETE FROM books WHERE book_id=%s", (src,))


def upsert_book_meta(conn: Connection, book_id: int, b) -> None:
    conn.execute("UPDATE books SET title=COALESCE(%s, title), author=COALESCE(%s, author), "
                 "publisher=COALESCE(%s, publisher), release_date=COALESCE(%s, release_date), updated_at=now() "
                 "WHERE book_id=%s", (b.title, b.author, b.publisher, b.release_date, book_id))


def snapshot(conn: Connection, book_id: int, producer: str, day: dt.date) -> int:
    return conn.execute(
        "INSERT INTO snapshots(book_id, producer, snapshot_date) VALUES (%s, %s, %s) "
        "ON CONFLICT (book_id, producer, snapshot_date) DO UPDATE SET last_received_at=now() RETURNING snapshot_id",
        (book_id, producer, day)).fetchone()["snapshot_id"]


# ----------------------------------------------------------------------------------------------- writes
def insert_observation(conn: Connection, o, producer: str, token: str, book_id: int, snap_id: int) -> int | None:
    """Returns the new observation_id, or None if this fact was stored before (duplicate)."""
    r = conn.execute(
        "INSERT INTO observations(obs_key, logical_key, snapshot_id, book_id, producer, source_type, source_id, "
        "source_url, section, collected_at, available_at, attribute, value, evidence_text, reference_level, method, "
        "method_version, ambiguity, review_status, schema_version, extracted_at, token_name) "
        "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) "
        "ON CONFLICT (obs_key) DO NOTHING RETURNING observation_id",
        (obs_key(producer, o), logical_key(o), snap_id, book_id, producer, o.source_type, o.source_id, o.source_url,
         o.section, o.collected_at, o.available_at, o.attribute, Jsonb(o.value), o.evidence_text, o.reference_level,
         o.method, o.method_version, o.ambiguity, o.review_status, o.schema_version, o.extracted_at, token)).fetchone()
    return r["observation_id"] if r else None


def upsert_coverage(conn: Connection, c, snap_id: int, token: str) -> None:
    conn.execute(
        "INSERT INTO coverage(snapshot_id, sections, items_total, items_read, gemini_mode, versions, token_name) "
        "VALUES (%s,%s,%s,%s,%s,%s,%s) ON CONFLICT (snapshot_id) DO UPDATE SET sections=excluded.sections, "
        "items_total=excluded.items_total, items_read=excluded.items_read, gemini_mode=excluded.gemini_mode, "
        "versions=excluded.versions, updated_at=now(), token_name=excluded.token_name",
        (snap_id, Jsonb(c.sections), c.items_total, c.items_read, c.gemini_mode, Jsonb(c.versions), token))


def audit(conn: Connection, token: str, endpoint: str, counts: dict, detail: Any = None) -> None:
    conn.execute("INSERT INTO audit_log(token_name, endpoint, accepted, duplicate, rejected, detail) "
                 "VALUES (%s,%s,%s,%s,%s,%s)", (token, endpoint, counts.get("accepted", 0), counts.get("duplicate", 0),
                                                counts.get("rejected", 0), Jsonb(detail) if detail else None))


# ----------------------------------------------------------------------------------------------- reads
OBS_COLUMNS = ("o.observation_id, b.isbn13, b.asin, s.snapshot_date, o.producer, o.source_type, o.source_id, "
               "o.source_url, o.section, o.collected_at, o.available_at, o.attribute, o.value, o.evidence_text, "
               "o.reference_level, o.method, o.method_version, o.ambiguity, o.review_status, o.schema_version, "
               "o.extracted_at, o.received_at")


def find_book(conn: Connection, key: str) -> dict | None:
    from . import ids
    try:
        isbn = ids.isbn13(key)
    except ValueError:
        isbn = None
    if isbn:
        return conn.execute("SELECT * FROM books WHERE isbn13=%s", (isbn,)).fetchone()
    try:
        a = ids.asin(key)
    except ValueError:
        return None
    return conn.execute("SELECT * FROM books WHERE asin=%s", (a,)).fetchone()


def jsonable(row: dict) -> dict:
    return {k: (v.isoformat() if isinstance(v, (dt.date, dt.datetime)) else v) for k, v in row.items()}
