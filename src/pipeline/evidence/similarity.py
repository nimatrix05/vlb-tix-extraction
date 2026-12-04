"""Near-duplicate detection with a 64-bit difference hash (dHash, Pillow only, no extra packages).

A match is only a *candidate*: two images that look alike can still carry different text (back cover, other
edition, extra claims). After OCR, candidates with nearly the same text are marked 'reuse_extraction' (a paid
model reads only one of them); all others 'keep_distinct'. Nothing is deleted; decisions are versioned.
"""
from __future__ import annotations

import re
import sqlite3
from collections import defaultdict
from pathlib import Path

from PIL import Image

from ..config import Settings
from ..db import now

SIM_VERSION = "sim-v1"
BANDS = 8          # 8 bands of 8 bits: two hashes within 7 bits always share one band exactly (pigeonhole)


def dhash(path: Path) -> tuple[str, int, int]:
    with Image.open(path) as im:
        im.seek(0)
        w, h = im.size
        g = im.convert("L").resize((9, 8), Image.LANCZOS)
    px = list(g.tobytes())
    bits = 0
    for row in range(8):
        for col in range(8):
            bits = (bits << 1) | (px[row * 9 + col] > px[row * 9 + col + 1])
    return f"{bits:016x}", w, h


def hamming(a: str, b: str) -> int:
    return (int(a, 16) ^ int(b, 16)).bit_count()


def compute_hashes(conn: sqlite3.Connection, settings: Settings) -> dict:
    rows = conn.execute("SELECT i.sha256, MIN(i.local_path) FROM images i LEFT JOIN image_hashes h "
                        "ON h.sha256=i.sha256 WHERE h.sha256 IS NULL GROUP BY i.sha256").fetchall()
    base, done, failed = settings.path(settings.images_dir), 0, 0
    for sha, rel in rows:
        try:
            hx, w, h = dhash(base / rel)
        except Exception:
            failed += 1
            continue
        conn.execute("INSERT OR IGNORE INTO image_hashes(sha256, dhash, width, height, computed_at) VALUES (?,?,?,?,?)",
                     (sha, hx, w, h, now()))
        done += 1
    conn.commit()
    return {"hashed": done, "unreadable": failed}


def _words(text: str | None) -> set[str]:
    return set(re.findall(r"[a-zäöüß0-9]{3,}", (text or "").lower()))


def text_overlap(a: str | None, b: str | None) -> float | None:
    wa, wb = _words(a), _words(b)
    if not wa and not wb:
        return 1.0
    if not wa or not wb:
        return 0.0
    return len(wa & wb) / len(wa | wb)


def find_similar(conn: sqlite3.Connection, settings: Settings) -> dict:
    """Candidate pairs (distance <= similarity_max_distance) via band index; decisions use OCR text overlap."""
    from .ocr import best_ocr
    hashes = conn.execute("SELECT sha256, dhash FROM image_hashes").fetchall()
    buckets: dict[tuple[int, str], list[str]] = defaultdict(list)
    for sha, hx in hashes:
        for b in range(BANDS):
            buckets[(b, hx[b * 2:b * 2 + 2])].append(sha)
    hx_of = dict(hashes)
    pairs: set[tuple[str, str]] = set()
    for members in buckets.values():
        if 1 < len(members) <= 500:          # very common bands (e.g. blank images) are skipped
            for i, a in enumerate(members):
                for b in members[i + 1:]:
                    if hamming(hx_of[a], hx_of[b]) <= settings.similarity_max_distance:
                        pairs.add(tuple(sorted((a, b))))
    reuse = keep = cand = 0
    for a, b in sorted(pairs):
        oa, ob = best_ocr(conn, settings, a), best_ocr(conn, settings, b)
        ov = text_overlap(oa["full_text"], ob["full_text"]) if oa and ob else None
        if ov is None:
            decision, why = "candidate", "OCR text not available yet"; cand += 1
        elif ov >= settings.similarity_text_overlap:
            decision, why = "reuse_extraction", f"looks alike and text overlap {ov:.2f}"; reuse += 1
        else:
            decision, why = "keep_distinct", f"looks alike but text differs (overlap {ov:.2f})"; keep += 1
        conn.execute("INSERT INTO image_similarity(sha256, similar_to, distance, text_overlap, decision, "
                     "decision_reason, filter_version, created_at) VALUES (?,?,?,?,?,?,?,?) "
                     "ON CONFLICT(sha256, similar_to, filter_version) DO UPDATE SET text_overlap=excluded.text_overlap, "
                     "decision=excluded.decision, decision_reason=excluded.decision_reason",
                     (b, a, hamming(hx_of[a], hx_of[b]), ov, decision, why, SIM_VERSION, now()))
    conn.commit()
    return {"similar_pairs": len(pairs), "reuse_extraction": reuse, "keep_distinct": keep, "undecided": cand}


def representative(conn: sqlite3.Connection, sha: str) -> str:
    """The image whose extraction a 'reuse_extraction' near-duplicate uses (lexically smallest hash)."""
    row = conn.execute("SELECT MIN(similar_to) FROM image_similarity WHERE sha256=? AND decision='reuse_extraction' "
                       "AND similar_to < sha256 AND filter_version=?", (sha, SIM_VERSION)).fetchone()
    return row[0] if row and row[0] else sha
