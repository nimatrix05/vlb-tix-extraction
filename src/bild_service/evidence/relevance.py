"""Image relevance filter: decides per book image whether a paid model may look at it. Versioned,
reversible, reasons stored. It never deletes and never stops local OCR."""
from __future__ import annotations

import json
import re
import sqlite3

from ..config import Settings
from ..db import now
from ..util import log
from .observations import fold

DEFAULT_POLICY = {
    "version": "policy-v1-default",
    "sections": {"archive": ["Autor / Autorin", "Autorin", "Autor", "Übersetzt von", "Illustriert von"],
                 "ocr_only": ["Cover", "Video", "Trailer", "Innenseite"],
                 "process": ["Bühne", "Marketing", "Werbemittel"]},
    "default": "uncertain", "min_words_to_keep_archived": 4}
DECISIONS = ("process", "ocr_only", "archive", "reuse", "uncertain")
CREDIT = re.compile(r"[@©]\s*[^|\n]{0,60}")      # photo credits; OCR reads '©' as '@'
CREDIT_WORDS = re.compile(r"\b(foto|fotos|photo|photography|fotografie|bild|copyright|honorarfrei|privat)\b.*",
                          re.I)


def content_words(text: str, author: str) -> int:
    """Words on an author/translator photo that are more than the person's name and a photo credit
    ('Romy Fölck © Kerstin Petermann' -> 0): only such words make the photo worth a look."""
    t = CREDIT_WORDS.sub(" ", CREDIT.sub(" ", text or ""))
    names = {fold(p) for p in re.split(r"[,\s\-]+", author or "") if len(p) >= 2}
    words = [w for w in re.findall(r"[A-Za-zÄÖÜäöüß]{3,}", t) if fold(w) not in names]
    if len(words) <= 4 and all(w[0].isupper() and not w.isupper() for w in words):
        return 0                                       # only names ('Asal Dardan Sarah Berger')
    return len(words)


def load_policy(settings: Settings) -> dict:
    path = settings.path(settings.image_policy_file)
    if not path.exists():
        log.warning("%s nicht gefunden - die eingebaute Standard-Bildrichtlinie wird verwendet", path)
        return DEFAULT_POLICY
    import yaml
    pol = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    if not isinstance(pol.get("version"), str) or not isinstance(pol.get("sections"), dict):
        raise ValueError(f"{path}: braucht 'version' (Text) und 'sections'")
    bad = set(pol["sections"]) - {"archive", "ocr_only", "process"}
    if bad or pol.get("default", "uncertain") not in DECISIONS:
        raise ValueError(f"{path}: unbekannte Abschnittsgruppe {sorted(bad)} oder default {pol.get('default')!r}")
    return pol


def _section_decision(policy: dict, section: str) -> str | None:
    s = (section or "").lower()
    best = None
    for decision, names in policy["sections"].items():       # longest matching prefix wins
        for n in names or []:
            if s.startswith(str(n).lower()) and (best is None or len(n) > len(best[1])):
                best = (decision, n)
    return best[0] if best else None


def decide_all(conn: sqlite3.Connection, settings: Settings) -> dict:
    from .captures import section_of
    from .ocr import best_ocr
    from .similarity import SIM_VERSION
    pol = load_policy(settings)
    ver = pol["version"]
    author_raw = {r[0]: r[1] or "" for r in conn.execute("SELECT isbn13, author FROM books")}
    author = {k: v.strip().lower() for k, v in author_raw.items()}
    first_seen: dict[str, tuple[str, str]] = {}
    counts = dict.fromkeys(DECISIONS, 0)
    rows = conn.execute("SELECT isbn13, image_id, sha256, rights_note FROM images ORDER BY isbn13, image_id").fetchall()
    for isbn, img, sha, note in rows:
        reasons = []
        sec = section_of(note)
        d = _section_decision(pol, sec)
        if d is None:
            d = pol.get("default", "uncertain")
            reasons.append(f"section '{sec or '?'}' not in policy -> {d}")
        else:
            reasons.append(f"section '{sec}' -> {d}")
        o = best_ocr(conn, settings, sha)
        if o is None:
            reasons.append("no OCR yet")
        if d == "archive" and o is not None:
            cw = content_words(o["full_text"], author_raw.get(isbn, ""))
            if cw >= pol.get("min_words_to_keep_archived", 4):
                d = "uncertain"
                reasons.append(f"but OCR found {cw} words besides name and photo credit -> kept")
        if d in ("process", "uncertain", "ocr_only"):
            prev = first_seen.get(sha)
            near = conn.execute("SELECT similar_to FROM image_similarity WHERE sha256=? AND decision='reuse_extraction' "
                                "AND filter_version=?", (sha, SIM_VERSION)).fetchall()
            others = [prev] if prev else []
            others += [(r2[0], r2[1]) for s2 in near for r2 in conn.execute(
                "SELECT isbn13, image_id FROM images WHERE sha256=? LIMIT 1", (s2[0],))]
            same = [x for x in others if x and (x[0] == isbn or (author.get(x[0]) and author.get(x[0]) == author.get(isbn)))]
            if same:
                reasons.append(f"same or near-same image as {same[0][0]}_{same[0][1]} (same book/author) -> reuse")
                d = "reuse"
            first_seen.setdefault(sha, (isbn, img))
        counts[d] += 1
        conn.execute("INSERT INTO image_filter_decisions(isbn13, image_id, sha256, policy_version, decision, "
                     "reasons_json, created_at) VALUES (?,?,?,?,?,?,?) ON CONFLICT(isbn13, image_id, policy_version) "
                     "DO UPDATE SET decision=excluded.decision, reasons_json=excluded.reasons_json, "
                     "created_at=excluded.created_at",
                     (isbn, img, sha, ver, d, json.dumps(reasons, ensure_ascii=False), now()))
    conn.commit()
    return {"policy_version": ver, "images": len(rows), **counts}


def decision_of(conn: sqlite3.Connection, settings: Settings, isbn: str, image_id: str) -> str | None:
    ver = load_policy(settings)["version"]
    r = conn.execute("SELECT decision FROM image_filter_decisions WHERE isbn13=? AND image_id=? AND policy_version=?",
                     (isbn, image_id, ver)).fetchone()
    return r[0] if r else None
