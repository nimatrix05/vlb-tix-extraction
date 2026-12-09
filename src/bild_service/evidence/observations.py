"""Observations: one common format for everything extracted - OCR rules, page structure, earlier ChatGPT/Claude
findings, the colleague's page data and (optionally) Gemini. Features are built from observations later;
observations themselves never decide a feature value."""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import unicodedata
from typing import Any, Literal, Optional

from pydantic import BaseModel, Field, field_validator

from ..config import Settings
from ..db import now
from ..util import log

SOURCE_TYPES = ("vlbtix_image", "vlbtix_page_text", "vlbtix_page_snapshot", "vlbtix_structured_field")
REFERENCE_LEVELS = ("current_book", "author", "earlier_book", "series", "comparison_title", "publisher", "other",
                    "unknown")
PAGE_VERSION = "pages-v2"     # v2 (04.12.2026): preview/related titles no longer count as page sections; previews as facts


class Observation(BaseModel):
    isbn13: str
    attribute: str = Field(pattern=r"^[a-z][a-z0-9_]{1,79}$")
    value: Any = None
    source_type: Literal["vlbtix_image", "vlbtix_page_text", "vlbtix_page_snapshot", "vlbtix_structured_field"]
    extraction_method: str
    method_version: str
    asin: Optional[str] = None
    sha256: Optional[str] = None
    image_id: Optional[str] = None
    capture_id: Optional[int] = None
    source_id: Optional[str] = None
    source_url: Optional[str] = None
    collected_at: Optional[str] = None
    source_available_at: Optional[str] = None
    raw_text: Optional[str] = None
    evidence: Optional[dict] = None
    reference_level: Optional[Literal["current_book", "author", "earlier_book", "series", "comparison_title",
                                      "publisher", "other", "unknown"]] = None
    applies_to_current_book: Optional[bool] = None
    ambiguity: Optional[str] = None
    review_status: str = "candidate"

    @field_validator("isbn13")
    @classmethod
    def _isbn(cls, v):
        if not re.fullmatch(r"97[89]\d{10}", v or ""):
            raise ValueError(f"keine ISBN-13: {v!r}")
        return v


def _h(*parts) -> str:
    return hashlib.sha1("|".join("" if p is None else str(p) for p in parts).encode("utf-8")).hexdigest()


def norm_value(v) -> str:
    return json.dumps(v, ensure_ascii=False, sort_keys=True) if not isinstance(v, str) else v.strip().lower()


def save(conn: sqlite3.Connection, obs: Observation, unique_extra: str = "") -> bool:
    """Insert once (idempotent). Returns True if new."""
    o = obs
    value_json = json.dumps(o.value, ensure_ascii=False)
    key = _h(o.isbn13, o.sha256, o.image_id, o.capture_id, o.source_type, o.source_id, o.attribute, value_json,
             o.extraction_method, o.method_version, unique_extra)
    cur = conn.execute(
        "INSERT OR IGNORE INTO observations(obs_key, logical_key, isbn13, asin, sha256, image_id, capture_id, "
        "source_type, source_id, source_url, collected_at, source_available_at, attribute, value_json, raw_text, "
        "evidence_json, reference_level, applies_to_current_book, extraction_method, method_version, ambiguity, "
        "review_status, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (key, _h(o.isbn13, o.attribute, norm_value(o.value)), o.isbn13, o.asin, o.sha256, o.image_id, o.capture_id,
         o.source_type, o.source_id, o.source_url, o.collected_at, o.source_available_at, o.attribute, value_json,
         o.raw_text, json.dumps(o.evidence, ensure_ascii=False) if o.evidence else None, o.reference_level,
         None if o.applies_to_current_book is None else int(o.applies_to_current_book), o.extraction_method,
         o.method_version, o.ambiguity, o.review_status, now()))
    return bool(cur.rowcount)


def fill_image_context(conn: sqlite3.Connection) -> int:
    """Image observations written without book/image details (Gemini answers, imported findings) get the ASIN,
    the image's source URL and its download time, like the OCR rows. Safe to run again."""
    cur = conn.execute(
        "UPDATE observations SET "
        "asin = COALESCE(asin, (SELECT b.asin FROM books b WHERE b.isbn13=observations.isbn13)), "
        "source_url = COALESCE(source_url, (SELECT i.source_url FROM images i WHERE i.isbn13=observations.isbn13 "
        "AND i.image_id=observations.image_id)), "
        "collected_at = COALESCE(collected_at, (SELECT i.downloaded_at FROM images i WHERE "
        "i.isbn13=observations.isbn13 AND i.image_id=observations.image_id)) "
        "WHERE source_type='vlbtix_image' AND (asin IS NULL OR source_url IS NULL OR collected_at IS NULL)")
    conn.commit()
    return cur.rowcount


# ------------------------------------------------------------------------------------------ OCR lexicon
def fold(text: str) -> str:
    t = (text or "").lower().replace("ß", "ss")
    t = unicodedata.normalize("NFKD", t)
    return "".join(c for c in t if not unicodedata.combining(c))


def squash(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", fold(text))


class Lexicon:
    def __init__(self, data: dict):
        if not isinstance(data.get("version"), str) or not isinstance(data.get("attributes"), dict):
            raise ValueError("die Wortliste braucht 'version' und 'attributes'")
        self.version = data["version"]
        self.attrs = {}
        for attr, spec in data["attributes"].items():
            if not re.fullmatch(r"[a-z][a-z0-9_]{1,79}", attr):
                raise ValueError(f"ungültiger Attributname {attr!r}")
            vals = [(v, [re.compile(p) for p in pats]) for v, pats in (spec.get("values") or {}).items()]
            hints = [(lvl, [re.compile(p) for p in pats]) for lvl, pats in (spec.get("reference_hints") or {}).items()]
            for lvl, _ in hints:
                if lvl not in REFERENCE_LEVELS:
                    raise ValueError(f"{attr}: unbekannte Bezugsebene {lvl!r}")
            self.attrs[attr] = {"values": vals, "ambiguity": spec.get("ambiguity"), "hints": hints}

    def match(self, text: str) -> list[tuple[str, str, str | None, str | None]]:
        """-> [(attribute, value, ambiguity, reference_hint)]; one hit per attribute+value."""
        sq = squash(text)
        hits = []
        for attr, spec in self.attrs.items():
            for value, pats in spec["values"]:
                if any(p.search(sq) for p in pats):
                    ref = next((lvl for lvl, ps in spec["hints"] if any(p.search(sq) for p in ps)), None)
                    hits.append((attr, value, spec["ambiguity"], ref))
        return hits


def load_lexicon(settings: Settings) -> Lexicon:
    import yaml
    path = settings.path(settings.ocr_lexicon_file)
    if not path.exists():
        raise FileNotFoundError(f"OCR-Wortliste fehlt: {path}")
    return Lexicon(yaml.safe_load(path.read_text(encoding="utf-8")) or {})


_FOLLOW = re.compile(r"(\d{1,3}(?:[.,]\d{3})*(?:[.,]\d{1,2})?|\d+)\s*(tsd\.?|tausend|k|mio\.?|millionen|m)?\s*"
                     r"(follower|abonnent|fans)", re.I)
_PLATFORMS = ("instagram", "tiktok", "youtube", "facebook", "spotify", "twitch", "x")


def parse_followers(text: str) -> list[tuple[int, str]]:
    out = []
    for m in _FOLLOW.finditer(fold(text)):
        num, unit = m.group(1), (m.group(2) or "").rstrip(".")
        if unit in ("tsd", "tausend", "k", "mio", "millionen", "m"):
            val = float(num.replace(".", "").replace(",", ".")) if "," in num else float(num)
            val *= 1_000 if unit in ("tsd", "tausend", "k") else 1_000_000
        else:
            val = float(num.replace(".", "").replace(",", ""))
        out.append((int(round(val)), m.group(0)))
    return out


def observe_ocr(conn: sqlite3.Connection, settings: Settings) -> dict:
    """OCR text of every image of every book -> observations (current lexicon version). Idempotent."""
    lex = load_lexicon(settings)
    rows = conn.execute(
        "SELECT i.isbn13, i.image_id, i.sha256, i.rights_note, i.source_url, i.downloaded_at, b.asin, o.engine, "
        "o.blocks_json, o.full_text FROM images i JOIN ocr_results o ON o.sha256=i.sha256 AND o.status='completed' "
        "AND o.params_version=? LEFT JOIN books b ON b.isbn13=i.isbn13 "
        "WHERE NOT EXISTS (SELECT 1 FROM observations x WHERE x.isbn13=i.isbn13 AND x.image_id=i.image_id "
        "AND x.extraction_method='ocr_rule' AND x.method_version=? AND x.evidence_json LIKE '%\"engine\": \"' || o.engine || '\"%') "
        "ORDER BY i.isbn13, i.image_id", (settings.ocr_params_version, lex.version + "|" + settings.ocr_params_version)
    ).fetchall()
    from .captures import section_of
    mv = lex.version + "|" + settings.ocr_params_version
    new = 0
    for isbn, img, sha, note, url, dl, asin, engine, blocks_json, full in rows:
        blocks = json.loads(blocks_json or "[]")
        sec = section_of(note)
        base = dict(isbn13=isbn, asin=asin, sha256=sha, image_id=img, source_type="vlbtix_image",
                    source_id=f"{isbn}_{img}", source_url=url, collected_at=dl, extraction_method="ocr_rule",
                    method_version=mv)
        found: dict[tuple[str, str], dict] = {}
        units = [(i, b["text"], b.get("box"), b.get("score")) for i, b in enumerate(blocks)]
        units.append((None, full or "", None, None))          # whole text: phrases split over lines
        for idx, text, box, score in units:
            for attr, value, amb, ref in lex.match(text):
                if (attr, value) not in found:
                    found[(attr, value)] = dict(raw_text=text[:500], ambiguity=amb,
                                                reference_level=ref or ("unknown" if amb else None),
                                                evidence={"engine": engine, "block": idx, "box": box, "score": score,
                                                          "section": sec})
        paid = ("advertising_channel", "paid_social_online") in found
        if ("advertising_channel", "search_ads") in found:      # 'Google-' + 'Display-Kampagne' over two lines
            found.pop(("social_platform_mention", "google"), None)
        for (attr, value), f in found.items():
            if attr == "social_platform_mention" and paid:
                f["ambiguity"] = None            # platform named together with explicit ad wording
            if f["reference_level"] and f["reference_level"] != "unknown" and attr != "comparison_title":
                f["ambiguity"] = None            # hint resolved who is meant (e.g. 'Bestsellerautorin')
            new += save(conn, Observation(attribute=attr, value=value, **base, **f), unique_extra=engine)
        for i, (val, raw) in enumerate(parse_followers(full or "")):
            plat = next((p for p in _PLATFORMS if p in fold(full or "")), None)
            new += save(conn, Observation(attribute="social_media_follower_count", value=val, raw_text=raw,
                                          reference_level="unknown", ambiguity="reference_level",
                                          evidence={"engine": engine, "platform": plat, "section": sec},
                                          **base), unique_extra=f"{engine}|{i}")
        new += save(conn, Observation(attribute="ocr_word_count", value=len((full or "").split()),   # also marks 'read'
                                      evidence={"engine": engine, "section": sec}, **base), unique_extra=engine)
    conn.commit()
    return {"lexicon_version": lex.version, "images_read": len(rows), "observations_new": new}


def _iso_day(d: str | None) -> str | None:
    m = re.fullmatch(r"(\d{2})\.(\d{2})\.(\d{4})", (d or "").strip())
    return f"{m.group(3)}-{m.group(2)}-{m.group(1)}" if m else None


def not_section_names(conn: sqlite3.Connection) -> dict[str, set[str]]:
    """Per book: headings that are the NAME of a preview/magazine or of another product (lower-case, first 60
    characters, as the page reader cuts them) - they are not page sections."""
    out: dict[str, set[str]] = {}
    for isbn, name in conn.execute("SELECT isbn13, preview_name FROM preview_memberships UNION ALL "
                                   "SELECT isbn13, title FROM product_relations").fetchall():
        if name:
            out.setdefault(isbn, set()).add(name.strip()[:60].lower())
    return out


def observe_pages(conn: sqlite3.Connection) -> dict:
    """Page structure per capture (sections present), the previews/magazines the book is listed in, and structured
    VLB-TIX fields already collected.
    Sections: a heading that is the NAME of a preview or of another product (its card title) is not a section."""
    new = n_prev = 0
    not_sections = not_section_names(conn)
    caps: dict[tuple[str, str], tuple[int, str, str]] = {}      # (isbn, day) -> latest capture of that day
    for cid, isbn, captured_at, page, secs in conn.execute(
            "SELECT capture_id, isbn13, captured_at, product_page, sections_json FROM captures "
            "ORDER BY captured_at").fetchall():
        caps[(isbn, (captured_at or "")[:10])] = (cid, captured_at, page)
        skip = not_sections.get(isbn, set())
        for s in json.loads(secs or "[]"):
            if s.strip()[:60].lower() in skip:
                continue
            new += save(conn, Observation(isbn13=isbn, capture_id=cid, attribute="page_section_present", value=s,
                                          source_type="vlbtix_structured_field", source_url=page,
                                          collected_at=captured_at, extraction_method="page_structure",
                                          method_version=PAGE_VERSION))
    # listed in a preview / trade magazine: dated by the preview itself (available_at), stored under the visit
    # that saw it - only if a visit of that same day exists (never dated back to an earlier visit)
    for isbn, name, pub, pdate, count, url, seen, kind in conn.execute(
            "SELECT isbn13, preview_name, preview_publisher, preview_date, product_count, preview_url, seen_at, kind "
            "FROM preview_memberships").fetchall():
        cap = caps.get((isbn, (seen or "")[:10]))
        if not name or cap is None:
            continue
        bits = [b for b in (pub, pdate, f"{count} Produkte" if count else None) if b]
        try:
            added = save(conn, Observation(
                isbn13=isbn, capture_id=cap[0], attribute="preview_listing", value=name.strip(),
                raw_text=(f"{name.strip()} ({', '.join(bits)})" if bits else name.strip())[:500],
                evidence={"preview_publisher": pub, "preview_date": pdate, "product_count": count,
                          "preview_url": url, "kind": kind},
                source_type="vlbtix_structured_field", source_url=cap[2], collected_at=seen,
                source_available_at=_iso_day(pdate), reference_level="current_book",
                extraction_method="page_structure", method_version=PAGE_VERSION))
            new += added
            n_prev += added
        except ValueError:
            continue
    for isbn, series, vol, seen in conn.execute(
            "SELECT isbn13, series_name, volume, seen_at FROM book_vlbtix_info WHERE series_name IS NOT NULL").fetchall():
        try:
            new += save(conn, Observation(isbn13=isbn, attribute="series_name", value=series, collected_at=seen,
                                          source_type="vlbtix_structured_field", extraction_method="page_structure",
                                          method_version=PAGE_VERSION))
            if vol is not None:
                new += save(conn, Observation(isbn13=isbn, attribute="series_volume", value=vol, collected_at=seen,
                                              source_type="vlbtix_structured_field",
                                              extraction_method="page_structure", method_version=PAGE_VERSION))
        except ValueError:
            continue
    conn.commit()
    return {"page_observations_new": new, "preview_listings_new": n_prev}


def import_llm_findings(conn: sqlite3.Connection) -> dict:
    """Earlier ChatGPT/Claude results (findings table) become observations, so nothing is lost."""
    new = 0
    rows = conn.execute(
        "SELECT f.isbn13, f.image_id, f.attribute, f.value, f.evidence, f.evidence_type, e.import_id, i.sha256, "
        "i.source_url, i.downloaded_at, b.asin FROM findings f JOIN extractions e ON e.extraction_id=f.extraction_id "
        "AND e.is_current=1 LEFT JOIN images i ON i.isbn13=f.isbn13 AND i.image_id=f.image_id "
        "LEFT JOIN books b ON b.isbn13=f.isbn13").fetchall()
    for isbn, img, attr, val, ev, et, imp, sha, url, dl, asin in rows:
        try:
            value = json.loads(val) if val else None
        except (TypeError, ValueError):
            value = val
        a = re.sub(r"[^a-z0-9_]+", "_", (attr or "").lower()).strip("_")[:79]
        if not re.fullmatch(r"[a-z][a-z0-9_]{1,79}", a or ""):
            continue
        try:
            new += save(conn, Observation(isbn13=isbn, asin=asin, sha256=sha, image_id=img, attribute=a, value=value,
                                          raw_text=(ev or "")[:500], evidence={"evidence_type": et},
                                          source_type="vlbtix_image", source_id=f"{isbn}_{img}", source_url=url,
                                          collected_at=dl, reference_level="unknown",
                                          extraction_method="llm_manual", method_version=f"import-{imp}"))
        except ValueError:
            continue
    conn.commit()
    log.info("%d frühere ChatGPT-/Claude-Befunde als Beobachtungen importiert", new)
    return {"llm_findings_new": new}
