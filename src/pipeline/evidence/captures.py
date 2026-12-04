"""Captures = one visit of a book page on a given day. They give every image and observation its DATE,
so features for a date only use what was visible on the page by then."""
from __future__ import annotations

import json
import re
import sqlite3

from ..db import now

_SECTION = re.compile(r"section '([^']*)'")


def section_of(rights_note: str | None) -> str:
    """'VLB-TIX section 'Bühne: Herbst'; basis: ...' -> 'Bühne'."""
    m = _SECTION.search(rights_note or "")
    return (m.group(1) if m else "").split(":")[0].strip()


def record_capture(conn: sqlite3.Connection, isbn13: str, product_page: str | None, source_ids: list[int],
                   sections: list[str] | None = None, captured_at: str | None = None,
                   method: str = "vlbtix_visit") -> int | None:
    """Store one visit with the images seen on it (by image_sources id). Returns capture_id."""
    ts = captured_at or now()
    rows = []
    if source_ids:
        q = ",".join("?" * len(source_ids))
        rows = conn.execute(
            f"SELECT i.image_id, i.sha256, i.rights_note FROM image_sources s JOIN images i "
            f"ON i.isbn13=s.isbn13 AND i.image_id=s.image_id WHERE s.source_id IN ({q})", source_ids).fetchall()
    secs = sorted(set((sections or []) + [section_of(r[2]) for r in rows]) - {""})
    cur = conn.execute("INSERT OR IGNORE INTO captures(isbn13, captured_at, capture_date, product_page, sections_json, "
                       "method) VALUES (?,?,?,?,?,?)", (isbn13, ts, ts[:10], product_page,
                                                         json.dumps(secs, ensure_ascii=False), method))
    if not cur.rowcount:
        return None
    cid = cur.lastrowid
    conn.executemany("INSERT OR IGNORE INTO capture_images(capture_id, isbn13, image_id, sha256, section) "
                     "VALUES (?,?,?,?,?)", [(cid, isbn13, r[0], r[1], section_of(r[2])) for r in rows])
    return cid


def backfill_captures(conn: sqlite3.Connection) -> dict:
    """One capture per book already collected before captures existed: dated by its last VLB-TIX lookup,
    containing all images saved for it. Runs only for books without any capture."""
    todo = conn.execute(
        "SELECT l.isbn13, l.checked_at, l.product_page FROM vlbtix_lookups l WHERE l.status IN "
        "('found','no_images','download_failed') AND NOT EXISTS (SELECT 1 FROM captures c WHERE c.isbn13=l.isbn13)"
    ).fetchall()
    n_img = 0
    for isbn, checked_at, page in todo:
        imgs = conn.execute("SELECT image_id, sha256, rights_note FROM images WHERE isbn13=?", (isbn,)).fetchall()
        secs = sorted({section_of(r[2]) for r in imgs} - {""})
        cur = conn.execute("INSERT OR IGNORE INTO captures(isbn13, captured_at, capture_date, product_page, "
                           "sections_json, method) VALUES (?,?,?,?,?,?)",
                           (isbn, checked_at, checked_at[:10], page, json.dumps(secs, ensure_ascii=False),
                            "backfill_from_lookup"))
        if cur.rowcount:
            conn.executemany("INSERT OR IGNORE INTO capture_images(capture_id, isbn13, image_id, sha256, section) "
                             "VALUES (?,?,?,?,?)", [(cur.lastrowid, isbn, r[0], r[1], section_of(r[2])) for r in imgs])
            n_img += len(imgs)
    conn.commit()
    return {"captures_backfilled": len(todo), "images_linked": n_img}


def latest_captures(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """The last capture per book and day (several visits on one day -> the latest counts)."""
    return conn.execute(
        "SELECT c.* FROM captures c JOIN (SELECT isbn13, capture_date, MAX(captured_at) m FROM captures "
        "GROUP BY isbn13, capture_date) x ON x.isbn13=c.isbn13 AND x.capture_date=c.capture_date AND x.m=c.captured_at "
        "ORDER BY c.capture_date, c.isbn13").fetchall()


def upcoming_for_revisit(conn: sqlite3.Connection, min_days: int = 6, today: str | None = None) -> list[str]:
    """Books not yet released whose last capture is at least `min_days` old: visited again so the export
    gets a dated before-release history (DATE = capture date)."""
    from datetime import date, timedelta
    t = date.fromisoformat(today) if today else date.today()
    cutoff = (t - timedelta(days=min_days)).isoformat()
    return [r[0] for r in conn.execute(
        "SELECT b.isbn13 FROM books b JOIN vlbtix_lookups l ON l.isbn13=b.isbn13 "
        "WHERE l.status IN ('found','no_images') AND b.publication_date >= ? "
        "AND COALESCE((SELECT MAX(capture_date) FROM captures c WHERE c.isbn13=b.isbn13), '') <= ? "
        "ORDER BY b.publication_date", (t.isoformat(), cutoff))]
