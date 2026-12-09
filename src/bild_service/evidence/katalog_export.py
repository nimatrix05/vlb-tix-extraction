"""export-katalog: die Rohdaten des Bild-Workflows als strukturiertes JSON je Katalogprodukt (Buchausgabe).

Eine Datei je Buchausgabe (`produkte/<isbn13>.json`), jede Angabe genau einmal:
    product   - Buchausgabe mit Kennungen (ISBN-13, ISBN-10, ASIN, VLB-TIX-Produkt-ID) und VLB-TIX-Angaben
    captures  - VLB-TIX-Besuche (Zeitpunkt, Art)
    sources   - Quellen: jedes Bild (Archivreferenz, Hash, URL, OCR-Textbloecke, durchlaufene Auswertungen `checks`)
                und jede Seite, darunter ihre Befunde `findings`
    page_data - aehnliche Produkte und Vorschauen, die noch kein eigener Befund sind

Ein Befund ist eine Aussage ueber eine Quelle (attribute + value). Haben mehrere Methoden dasselbe gefunden
(z. B. OCR und Gemini "newsletter" auf demselben Bild), ist es EIN Befund mit mehreren Eintraegen in `found_by`,
jeder mit seiner eigenen Evidenz und Version.

Ohne Wiederholungen: Was die uebergeordnete Ebene traegt (ISBN, ASIN, Bild-ID, Hash, Bild-URL, Produktseite,
Besuchszeit, Box und Score eines OCR-Textblocks ...), steht nur dort; leere Felder entfallen. Verarbeitungsvermerke
(ocr_word_count, gemini_no_findings ...) stehen als `checks` beim Bild statt als Befund. Standard: je Bild bzw. Seite
und Methode nur die juengste Version; `all_versions` (--all-versions) nimmt aeltere Wortlisten/Prompts mit.
Werte, Rohtexte und Evidenzen bleiben unveraendert: `restore_observations` stellt die gespeicherten Rohzeilen der
Befunde aus einer Datei wieder her (Regeln in docs/datenvertrag_katalogprodukt.md).

Bilder werden inhaltsadressiert archiviert: eine Datei je SHA-256 unter `image_archive_dir` (Hardlink, wenn
moeglich, sonst Kopie). Jede Buchausgabe behaelt ihre eigene Zuordnung zum Bild.
Die lokale Datenbank wird nur gelesen. Keine Netzwerkzugriffe, keine API-Kosten, kein Code fuer die
Zieldatenbank: send-db (db_service.py) liefert dieselben Dateien an den DB-Dienst, der sie in MariaDB schreibt.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from ..config import Settings
from ..util import log

SCHEMA_VERSION = "katalogprodukt-v2"
SCHEMA_FILE = "docs/schema/katalogprodukt-v2.schema.json"
METHODS = ("ocr_rule", "gemini", "page_structure", "llm_manual")
_PRODUCT_ID = re.compile(r"/app/products/([0-9a-fA-F]{16,})")
_EXT = {"JPEG": "jpg", "JPG": "jpg", "PNG": "png", "WEBP": "webp", "GIF": "gif"}
PRODUCT_URL = "https://www.vlbtix.de/app/products/{}"
MARKER_RESULT = {"gemini_no_findings": "no_findings", "image_unreadable": "unreadable"}
FIXED_EVIDENCE_TYPE = {"ocr_rule": "visible_text", "page_structure": "structured_field"}   # not repeated per entry
_EMPTY = (None, "", [], {})


# ------------------------------------------------------------------------------------------------ kennungen (AP 1)
def product_ids(isbn13: str, product_page: str | None) -> dict:
    """ISBN-10 and VLB-TIX product id, derived from data already stored (no new request).
    The EAN of a book is the ISBN-13 (same digits), so it is not repeated."""
    from ..sources.vlbtix_playwright import isbn13_to_10
    m = _PRODUCT_ID.search(product_page or "")
    return {"isbn10": isbn13_to_10(isbn13), "vlbtix_product_id": m.group(1).lower() if m else None}


# ------------------------------------------------------------------------------------------------ evidenztyp (AP 5)
def evidence_type(method: str, raw_text: str | None, evidence: dict | None, ocr_squashed: str) -> str | None:
    """How the finding was obtained. Derived; the raw fields stay as they are.
    gemini: 'visible_text' when at least 60 % of the quoted words occur in the image's OCR text, otherwise
    'visual_observation'. llm_manual: the evidence type stored with the finding."""
    from .observations import squash
    if method in FIXED_EVIDENCE_TYPE:
        return FIXED_EVIDENCE_TYPE[method]
    if method == "llm_manual":
        return evidence.get("evidence_type") if isinstance(evidence, dict) else None
    if method == "gemini":
        words = [w for w in (squash(x) for x in re.split(r"\W+", raw_text or "")) if len(w) >= 3]
        if not words or not ocr_squashed:
            return "visual_observation"
        return "visible_text" if sum(w in ocr_squashed for w in words) / len(words) >= 0.6 else "visual_observation"
    return None


def source_key(isbn13: str, image_id: str | None, capture_id: int | None) -> str:
    """One source per product and image, per product and visit, or the book data."""
    if image_id:
        return f"bild:{isbn13}:{image_id}"
    if capture_id:
        return f"seite:{isbn13}:{capture_id}"
    return f"seite:{isbn13}:buchdaten"


# ------------------------------------------------------------------------------------------------ bildarchiv (AP 3)
def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def archive_image(settings: Settings, local_path: str | None, sha: str, fmt: str | None,
                  cache: dict[str, tuple[str | None, str]]) -> tuple[str | None, str]:
    """Put the file once into the archive under <sha[:2]>/<sha>.<ext>. Returns (storage_ref, status):
    archived (new), present (already there), missing (no local file), hash_mismatch (file differs from its hash)."""
    if sha in cache:
        return cache[sha]
    src = settings.path(settings.images_dir) / (local_path or "")
    ext = _EXT.get((fmt or "").upper()) or (src.suffix.lstrip(".").lower() or "bin")
    ref = f"{sha[:2]}/{sha}.{ext}"
    dst = settings.path(settings.image_archive_dir) / ref
    if dst.is_file():
        res = (ref, "present")
    elif not local_path or not src.is_file():
        res = (None, "missing")
    elif _sha256(src) != sha:
        res = (None, "hash_mismatch")
    else:
        dst.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.link(src, dst)                 # same drive: no extra disk space
        except OSError:
            shutil.copy2(src, dst)
        res = (ref, "archived")
    cache[sha] = res
    return res


# ------------------------------------------------------------------------------------------------ auswahl
def select_books(conn: sqlite3.Connection, asins=None, isbns=None, all_books: bool = False,
                 since: str | None = None) -> list[str]:
    from .runbook import resolve_ids
    out: list[str] = []
    for a in asins or []:
        out.append(resolve_ids(conn, asin=a)[0])
    for i in isbns or []:
        out.append(resolve_ids(conn, isbn=i)[0])
    known = {r[0] for r in conn.execute("SELECT isbn13 FROM books")}
    missing = [e for e in out if e not in known]
    if missing:
        raise ValueError(f"nicht in Ihrer Buchliste (zuerst import-books oder run-book): {', '.join(missing)}")
    if all_books or since:
        q = ("SELECT isbn13 FROM captures" + (" WHERE captured_at >= ?" if since else "") + " UNION "
             "SELECT isbn13 FROM observations" + (" WHERE created_at >= ?" if since else ""))
        out += [r[0] for r in conn.execute(q, (since, since) if since else ())]
    if not (asins or isbns or all_books or since):
        raise ValueError("Bücher wählen: --asin, --isbn (beide mehrfach möglich), --since JJJJ-MM-TT oder --all")
    return sorted(dict.fromkeys(out))




# ------------------------------------------------------------------------------------------------ ohne wiederholungen
def _n(v):
    """Numbers compared by value (586 == 586.0), lists and objects element by element."""
    if isinstance(v, bool) or v is None:
        return v
    if isinstance(v, (int, float)):
        return float(v)
    if isinstance(v, (list, tuple)):
        return [_n(x) for x in v]
    if isinstance(v, dict):
        return {k: _n(x) for k, x in v.items()}
    return v


def _empty(v) -> bool:
    return v is None or v == "" or v == [] or v == {}


def _clean(d: dict, parent: dict | None = None) -> dict:
    """Fields the parent level carries with the same value are left out (absent = the parent's value); so are empty
    fields the parent does not have (absent = no value). A value that differs from the parent's stays, even null."""
    parent = parent or {}
    out = {}
    for k, v in d.items():
        if k in parent:
            if _n(parent[k]) == _n(v):
                continue
        elif _empty(v):
            continue
        out[k] = v
    return out


def _ocr_text(blocks) -> str:
    return "\n".join(str(b.get("text") or "") for b in blocks or [] if isinstance(b, dict))


def _preview_text(value, ev) -> str | None:
    """raw_text of a preview_listing finding as the page reader builds it: 'name (publisher, date, N Produkte)'."""
    if not isinstance(value, str) or not isinstance(ev, dict):
        return None
    cnt = ev.get("product_count")
    bits = [b for b in (ev.get("preview_publisher"), ev.get("preview_date"), f"{cnt} Produkte" if cnt else None) if b]
    return (f"{value.strip()} ({', '.join(bits)})" if bits else value.strip())[:500]


def _ocr_entry(o: dict) -> dict:
    """OCR result of an image. `full_text` (the blocks' texts, one per line) and `word_count` (its words) are left
    out when they follow from the blocks."""
    blocks = _json(o["blocks_json"]) or []
    e = {k: o[k] for k in ("engine", "engine_version", "params_version", "status", "full_text", "mean_score",
                           "word_count", "duration_ms", "error", "created_at")} | {"blocks": blocks}
    if _ocr_text(blocks) == (o["full_text"] or ""):
        e.pop("full_text")
    if o["word_count"] == len((o["full_text"] or "").split()):
        e.pop("word_count")
    return _clean(e)


def _ocr_restored(e: dict) -> dict:
    full = e["full_text"] if "full_text" in e else _ocr_text(e.get("blocks"))
    return e | {"full_text": full, "word_count": e["word_count"] if "word_count" in e else len(full.split())}


def _context(src: dict, product: dict, caps: dict) -> tuple[dict, dict]:
    """(parent fields every finding of this source inherits, OCR context). Used by the export AND by
    restore_observations, so leaving out and restoring follow the same rules."""
    page = PRODUCT_URL.format(product["vlbtix_product_id"]) if product.get("vlbtix_product_id") else None
    ocr = src.get("ocr") or []
    ctx = {"engine": ocr[-1].get("engine") if ocr else None, "blocks": ocr[-1].get("blocks") or [] if ocr else [],
           "section": src.get("section")}
    if src["source_type"] == "vlbtix_image" and "sha256" in src:
        return {"sha256": src["sha256"], "capture_id": None, "source_type": src["source_type"],
                "source_id": f"{product['isbn13']}_{src['image_id']}", "source_url": src.get("source_url"),
                "collected_at": src.get("downloaded_at")}, ctx
    if "image_id" in src:                                   # image no longer in the image list
        return {"source_type": src["source_type"], "capture_id": None}, ctx
    cap = caps.get(src.get("capture_id")) or {}
    return {"sha256": None, "capture_id": src.get("capture_id"), "source_type": src["source_type"], "source_id": None,
            "source_url": cap.get("product_page", page) if cap else None,
            "collected_at": cap.get("captured_at")}, ctx


def _slim_evidence(ev, method: str, etype, ctx: dict, check: dict | None):
    """Evidence without what the image, its OCR block or the check already says."""
    if not isinstance(ev, dict):
        return ev
    ev = dict(ev)
    if method == "ocr_rule":
        if "engine" in ev and ev["engine"] == ctx["engine"]:
            del ev["engine"]
        if "section" in ev and ev["section"] == ctx["section"]:
            del ev["section"]
        b, blocks = ev.get("block"), ctx["blocks"]
        if type(b) is int and 0 <= b < len(blocks) and isinstance(blocks[b], dict):
            for k in ("box", "score"):
                if k in ev and k in blocks[b] and _n(ev[k]) == _n(blocks[b][k]):
                    del ev[k]
    if method == "llm_manual" and etype is not None and ev.get("evidence_type") == etype:
        del ev["evidence_type"]
    if method == "gemini" and check and "image_type" in check and "image_type" in ev \
            and ev["image_type"] == check["image_type"]:
        del ev["image_type"]
    return ev


def _full_evidence(ev, method: str, etype, ctx: dict, check: dict | None):
    """Inverse of _slim_evidence."""
    if ev is not None and not isinstance(ev, dict):
        return ev
    ev = dict(ev or {})
    if method == "ocr_rule":
        if ctx["engine"] is not None:
            ev.setdefault("engine", ctx["engine"])
        ev.setdefault("section", ctx["section"])
        b, blocks = ev.get("block"), ctx["blocks"]
        if type(b) is int and 0 <= b < len(blocks) and isinstance(blocks[b], dict):
            for k in ("box", "score"):
                if k in blocks[b]:
                    ev.setdefault(k, blocks[b][k])
    if method == "llm_manual" and etype is not None:
        ev.setdefault("evidence_type", etype)
    if method == "gemini" and check and "image_type" in check:
        ev.setdefault("image_type", check["image_type"])
    return ev or None


def _marker_check(ck: dict, attr: str, value, ev, ctx: dict, ocr_words: int | None) -> None:
    """A processing note becomes part of the image's check instead of a finding."""
    if attr == "ocr_word_count":                     # the word list ran; the count is in the OCR block
        if value != ocr_words:
            ck["word_count"] = value
    elif attr == "gemini_no_accounts":               # username check: none found (true) or image unreadable (false)
        ck["result"] = "no_accounts" if value else "unreadable"
    else:
        ck["result"] = MARKER_RESULT.get(attr, attr)
        if value is not True:
            ck["value"] = value
    rest = _slim_evidence(ev, "ocr_rule", None, ctx, None)
    if isinstance(rest, dict):
        ck.update({k: v for k, v in rest.items() if k not in ck})
    elif rest is not None:
        ck["evidence"] = rest


# ------------------------------------------------------------------------------------------------ export (AP 2)
def _rows(conn, sql: str, isbns: list[str]) -> list[dict]:
    out: list[dict] = []
    for i in range(0, len(isbns), 500):
        part = isbns[i:i + 500]
        out += [dict(r) for r in conn.execute(sql.format(q=",".join("?" * len(part))), part)]
    return out


def _json(v):
    if v is None:
        return None
    try:
        return json.loads(v)
    except (TypeError, ValueError):
        return v


def _group(rows: list[dict], key: str) -> dict:
    g: dict = {}
    for r in rows:
        g.setdefault(r[key], []).append(r)
    return g


def _without(row: dict | None, *keys: str) -> dict:
    return {k: v for k, v in (row or {}).items() if k not in keys}


def _findings(src: dict, rows: list[dict], product: dict, caps: dict, markers: set[str], ocr_sq: str,
              current: set, all_versions: bool, totals: dict) -> None:
    """Fill src['findings'] (one per attribute + value, all methods that found it) and src['checks']."""
    from .observations import norm_value
    ref, ctx = _context(src, product, caps)
    ocr = src.get("ocr") or []
    ocr_words = _ocr_restored(ocr[-1])["word_count"] if ocr else None
    is_image = src["source_type"] == "vlbtix_image"

    def cur(o):
        return (o["isbn13"], o["image_id"] or "", o["extraction_method"], o["method_version"]) in current

    checks: dict[tuple[str, str], dict] = {}
    types: dict[tuple[str, str], list] = {}
    for o in rows:
        k = (o["extraction_method"], o["method_version"])
        if is_image or o["attribute"] in markers:
            checks.setdefault(k, {"extraction_method": k[0], "method_version": k[1]}
                              | ({"current_version": cur(o)} if all_versions else {}))
        if o["attribute"] not in markers and o["extraction_method"] == "gemini":
            ev = _json(o["evidence_json"])
            types.setdefault(k, []).append((ev.get("image_type"),) if isinstance(ev, dict) and "image_type" in ev
                                           else None)
    for k, ts in types.items():                      # the image type Gemini gave, once per check (may be null)
        if k in checks and ts[0] is not None and all(t == ts[0] for t in ts):
            checks[k]["image_type"] = ts[0][0]

    found: dict[tuple[str, str], dict] = {}
    for o in rows:
        ev, val, m = _json(o["evidence_json"]), _json(o["value_json"]), o["extraction_method"]
        k = (m, o["method_version"])
        if o["attribute"] in markers:
            _marker_check(checks[k], o["attribute"], val, ev, ctx, ocr_words)
            totals["markers"] += 1
            continue
        etype = evidence_type(m, o["raw_text"], ev, ocr_sq)
        f = found.setdefault((o["attribute"], norm_value(val)), {"attribute": o["attribute"], "value": val,
                                                                "found_by": []})
        built = o["attribute"] == "preview_listing" and o["raw_text"] is not None \
            and o["raw_text"] == _preview_text(val, ev)          # 'name (publisher, date, N Produkte)'
        entry = {"extraction_method": m, "method_version": o["method_version"],
                 **({"current_version": cur(o)} if all_versions else {}),
                 "value": val, "raw_text": None if built else o["raw_text"],
                 "evidence": _slim_evidence(ev, m, etype, ctx, checks.get(k)),
                 "evidence_type": None if m in FIXED_EVIDENCE_TYPE else etype, "reference_level": o["reference_level"],
                 "applies_to_current_book": o["applies_to_current_book"], "ambiguity": o["ambiguity"],
                 "source_available_at": o["source_available_at"], "collected_at": o["collected_at"],
                 "review_status": o["review_status"], "created_at": o["created_at"], "obs_key": o["obs_key"],
                 "sha256": o["sha256"], "capture_id": o["capture_id"], "source_type": o["source_type"],
                 "source_id": o["source_id"], "source_url": o["source_url"]}
        e = _clean(entry, ref | {"value": f["value"]})
        if o["attribute"] == "preview_listing" and not built:
            e["raw_text"] = o["raw_text"]            # kept, even null: absent means "built from value + evidence"
        if m == "ocr_rule" and ev is None:
            e["evidence"] = None                     # absent would mean "engine and section of the image"
        f["found_by"].append(e)
        totals["entries"] += 1
    src["findings"] = list(found.values())
    totals["findings"] += len(found)
    totals["merged"] += sum(len({e["extraction_method"] for e in f["found_by"]}) > 1 for f in found.values())
    if checks:
        src["checks"] = list(checks.values())
        totals["checks"] += len(checks)


def export_katalog(conn: sqlite3.Connection, settings: Settings, asins=None, isbns=None, all_books: bool = False,
                   since: str | None = None, out_dir: str | None = None, archive: bool = True,
                   created_at: str | None = None, all_versions: bool = False) -> dict:
    from .captures import section_of
    from .observations import PAGE_VERSION, load_lexicon, not_section_names, squash
    from .push_store import latest_versions
    from .relevance import load_policy
    books = select_books(conn, asins, isbns, all_books, since)
    created_at = created_at or datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    stamp = created_at[:19].replace(":", "").replace("-", "")
    out = Path(out_dir) if out_dir else settings.path(settings.outputs_dir) / "katalog_export" / stamp
    (out / "produkte").mkdir(parents=True, exist_ok=True)
    markers = set(settings.feature_store_skip_attributes)
    versions = {"ocr": settings.ocr_params_version, "lexicon": load_lexicon(settings).version,
                "filter": load_policy(settings)["version"], "prompt": settings.gemini_prompt_version,
                "pages": PAGE_VERSION}
    current = latest_versions(conn, list(METHODS))
    skip_names = not_section_names(conn)

    book = {r["isbn13"]: r for r in _rows(conn, "SELECT * FROM books WHERE isbn13 IN ({q})", books)}
    info = {r["isbn13"]: r for r in _rows(conn, "SELECT * FROM book_vlbtix_info WHERE isbn13 IN ({q})", books)}
    lookup = {r["isbn13"]: r for r in _rows(conn, "SELECT * FROM vlbtix_lookups WHERE isbn13 IN ({q})", books)}
    caps = _group(_rows(conn, "SELECT * FROM captures WHERE isbn13 IN ({q}) ORDER BY captured_at", books), "isbn13")
    capimg = _group(_rows(conn, "SELECT * FROM capture_images WHERE isbn13 IN ({q})", books), "isbn13")
    imgs = _group(_rows(conn, "SELECT * FROM images WHERE isbn13 IN ({q}) ORDER BY image_id", books), "isbn13")
    filt = _group(_rows(conn, "SELECT * FROM image_filter_decisions WHERE isbn13 IN ({q}) ORDER BY created_at",
                        books), "isbn13")
    obs = _group(_rows(conn, "SELECT * FROM observations WHERE isbn13 IN ({q}) ORDER BY observation_id", books),
                 "isbn13")
    prev = _group(_rows(conn, "SELECT * FROM preview_memberships WHERE isbn13 IN ({q})", books), "isbn13")
    rel = _group(_rows(conn, "SELECT * FROM product_relations WHERE isbn13 IN ({q})", books), "isbn13")
    shas = sorted({i["sha256"] for rows in imgs.values() for i in rows})
    ocr = _group([dict(r) for i in range(0, len(shas), 500) for r in conn.execute(
        f"SELECT * FROM ocr_results WHERE sha256 IN ({','.join('?' * len(shas[i:i + 500]))}) ORDER BY created_at",
        shas[i:i + 500])], "sha256") if shas else {}

    cache: dict[str, tuple[str | None, str]] = {}
    totals = {"products": 0, "sources": 0, "image_sources": 0, "findings": 0, "entries": 0, "merged": 0,
              "checks": 0, "markers": 0, "older_versions_left_out": 0, "observations_read": 0,
              "archived": 0, "present": 0, "missing": 0, "hash_mismatch": 0, "not_archived": 0}
    files: dict[str, str] = {}
    for isbn in books:
        b, lk = book.get(isbn) or {}, lookup.get(isbn) or {}
        cap_rows = caps.get(isbn, [])
        pages = [c.get("product_page") for c in reversed(cap_rows)] + [lk.get("product_page")]
        ids = product_ids(isbn, next((u for u in pages if u and _PRODUCT_ID.search(u)), None))
        page = PRODUCT_URL.format(ids["vlbtix_product_id"]) if ids["vlbtix_product_id"] else None
        product = _clean({**{k: b.get(k) for k in ("isbn13",)}, **ids,
                          **{k: b.get(k) for k in ("asin", "title", "author", "publisher", "publication_date",
                                                   "source_ref", "status", "created_at", "updated_at", "book_id")}},
                         {"book_id": f"bk_{isbn}"})
        captures = [_clean({k: c[k] for k in ("capture_id", "captured_at", "method", "capture_date",
                                              "product_page")},
                           {"capture_date": (c["captured_at"] or "")[:10], "product_page": page})
                    for c in cap_rows]
        cap_by_id = {c["capture_id"]: c for c in captures}
        seen_in: dict[str, list[int]] = {}
        sec_of: dict[str, str] = {}
        for ci in capimg.get(isbn, []):
            seen_in.setdefault(ci["image_id"], []).append(ci["capture_id"])
            sec_of.setdefault(ci["image_id"], ci["section"])
        ocr_sq = {i["image_id"]: squash(" ".join(o["full_text"] or "" for o in ocr.get(i["sha256"], [])))
                  for i in imgs.get(isbn, [])}

        sources: dict[str, dict] = {}
        for i in imgs.get(isbn, []):
            key = source_key(isbn, i["image_id"], None)
            first = i["sha256"] not in cache          # count each file once, however many editions share it
            ref, status = archive_image(settings, i["local_path"], i["sha256"], i["format"], cache) if archive \
                else (None, "not_archived")
            if first or not archive:
                totals[status] += 1
            fd = [{"policy_version": f["policy_version"], "decision": f["decision"],
                   "reasons": _json(f["reasons_json"]), "created_at": f["created_at"]}
                  for f in filt.get(isbn, []) if f["image_id"] == i["image_id"]]
            oc = [_ocr_entry(o) for o in ocr.get(i["sha256"], [])]
            src = _clean({"source_key": key, "source_type": "vlbtix_image",
                          **{k: i[k] for k in ("image_id", "image_key", "source_url", "source_page", "local_path",
                                               "sha256", "width", "height", "format", "bytes", "downloaded_at",
                                               "rights_note", "analysis_status")},
                          "section": sec_of.get(i["image_id"]) or section_of(i["rights_note"]),
                          "storage_ref": ref, "archive_status": status,
                          "captures": sorted(seen_in.get(i["image_id"], [])),
                          "filter_decisions": fd if all_versions else fd[-1:],
                          "ocr": oc if all_versions else oc[-1:]},
                         {"image_key": f"{isbn}_{i['image_id']}", "source_page": page})
            sources[key] = src
        for c in cap_rows:
            key = source_key(isbn, None, c["capture_id"])
            sources[key] = {"source_key": key, "source_type": "vlbtix_structured_field",
                            "capture_id": c["capture_id"]}

        by_src: dict[str, list[dict]] = {}
        for o in obs.get(isbn, []):
            totals["observations_read"] += 1
            if not all_versions and (isbn, o["image_id"] or "", o["extraction_method"],
                                     o["method_version"]) not in current:
                totals["older_versions_left_out"] += 1
                continue
            key = source_key(isbn, o["image_id"], o["capture_id"])
            if key not in sources:     # e.g. series facts (no visit) or an image no longer in the list
                sources[key] = {"source_key": key, "source_type": o["source_type"],
                                **({"image_id": o["image_id"], "image_missing": True} if o["image_id"] else {})}
            by_src.setdefault(key, []).append(o)
        for key, src in sources.items():
            _findings(src, by_src.get(key, []), product, cap_by_id, markers, ocr_sq.get(src.get("image_id"), ""),
                      current, all_versions, totals)

        doc = {"schema_version": SCHEMA_VERSION,
               "export": {"created_at": created_at, "all_versions": all_versions},
               "product": product, "captures": captures, "sources": list(sources.values())}
        # page records that a finding already states in full are not repeated
        rows = restore_observations(doc)
        sec_found = {(r["capture_id"], r["value"]) for r in rows if r["attribute"] == "page_section_present"}
        skip = skip_names.get(isbn, set())
        for c, row in zip(captures, cap_rows):
            rest = [x for x in (_json(row["sections_json"]) or []) if (row["capture_id"], x) not in sec_found
                    and str(x).strip()[:60].lower() not in skip]
            if rest:
                c["sections"] = rest                  # names no finding states yet (visit not evaluated)
        inf = _without(info.get(isbn), "isbn13")
        for col, attr in (("series_name", "series_name"), ("volume", "series_volume")):
            if inf.get(col) is not None and any(r["attribute"] == attr and _n(r["value"]) == _n(inf[col])
                                                and r["collected_at"] == inf.get("seen_at") for r in rows):
                del inf[col]
        product |= _clean({"vlbtix_info": _clean(inf),
                           "vlbtix_lookup": _clean(_without(lk, "isbn13"), {"product_page": page})})
        listed = {(r["value"], json.dumps(r["evidence"], sort_keys=True, default=str), r["collected_at"])
                  for r in rows if r["attribute"] == "preview_listing"}
        previews = [_clean(_without(x, "isbn13")) for x in prev.get(isbn, [])
                    if ((x.get("preview_name") or "").strip(),
                        json.dumps({k: x.get(k) for k in ("preview_publisher", "preview_date", "product_count",
                                                          "preview_url", "kind")}, sort_keys=True, default=str),
                        x.get("seen_at")) not in listed]
        doc["page_data"] = _clean({"previews": previews,
                                   "related_products": [_clean(_without(x, "isbn13")) for x in rel.get(isbn, [])]})
        path = out / "produkte" / f"{isbn}.json"
        text = json.dumps(doc, ensure_ascii=False, indent=2, default=str)
        path.write_text(text + "\n", encoding="utf-8")
        files[path.name] = hashlib.sha256((text + "\n").encode("utf-8")).hexdigest()
        totals["products"] += 1
        totals["sources"] += len(sources)
        totals["image_sources"] += len(imgs.get(isbn, []))

    schema = settings.path(SCHEMA_FILE)
    if schema.is_file():
        shutil.copy2(schema, out / schema.name)
    manifest = {"schema_version": SCHEMA_VERSION, "created_at": created_at, "producer": settings.feature_store_producer,
                "versions": versions, "all_versions": all_versions,
                "image_archive_root": settings.image_archive_dir if archive else None,
                "product_page": PRODUCT_URL.format("<vlbtix_product_id>"),
                "selection": {"asins": asins or [], "isbns": isbns or [], "all": all_books, "since": since},
                "totals": totals, "files_sha256": files}
    (out / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    log.info("export-katalog: %d Produkt(e) -> %s", totals["products"], out)
    return {"folder": str(out), **totals, "summary_text": _summary(out, totals, archive, all_versions, settings)}


# ------------------------------------------------------------------------------------------------ wiederherstellen
def restore_observations(doc: dict) -> list[dict]:
    """The stored rows behind the findings of one export file: the columns of the local `observations` table
    (value as JSON value, evidence as object), without the local row id. `asin` is the product's ASIN; processing
    notes are in `checks` and not restored as rows. Proves that leaving out repeats loses nothing."""
    from .observations import _h, norm_value
    p = doc["product"]
    caps = {c["capture_id"]: c for c in doc.get("captures", [])}
    out = []
    for src in doc["sources"]:
        ref, ctx = _context(src, p, caps)
        checks = {(c["extraction_method"], c["method_version"]): c for c in src.get("checks", [])}
        for f in src["findings"]:
            for e in f["found_by"]:
                r = ref | {"value": f["value"]} | e
                m, ck = r["extraction_method"], checks.get((r["extraction_method"], r["method_version"])) or {}
                r["evidence"] = None if "evidence" in e and e["evidence"] is None else \
                    _full_evidence(r.get("evidence"), m, r.get("evidence_type"), ctx, ck)
                if f["attribute"] == "preview_listing" and "raw_text" not in e:
                    r["raw_text"] = _preview_text(r["value"], r["evidence"])
                row = {"obs_key": r["obs_key"], "isbn13": p["isbn13"], "asin": p.get("asin"),
                       "sha256": r.get("sha256"), "image_id": src.get("image_id"), "capture_id": r.get("capture_id"),
                       "source_type": r["source_type"], "source_id": r.get("source_id"),
                       "source_url": r.get("source_url"), "collected_at": r.get("collected_at"),
                       "source_available_at": r.get("source_available_at"), "attribute": f["attribute"],
                       "value": r["value"], "raw_text": r.get("raw_text"), "evidence": r["evidence"],
                       "reference_level": r.get("reference_level"),
                       "applies_to_current_book": r.get("applies_to_current_book"), "extraction_method": m,
                       "method_version": r["method_version"], "ambiguity": r.get("ambiguity"),
                       "review_status": r.get("review_status"), "created_at": r.get("created_at")}
                row["logical_key"] = _h(p["isbn13"], f["attribute"], norm_value(r["value"]))
                out.append(row)
    return out


def _summary(out: Path, t: dict, archive: bool, all_versions: bool, settings: Settings) -> str:
    lines = [f"export-katalog  ->  {t['products']} Buchausgabe(n)", "",
             f"Ordner         {out}",
             f"Dateien        produkte/<isbn13>.json, manifest.json, {Path(SCHEMA_FILE).name}",
             f"Quellen        {t['sources']} (davon {t['image_sources']} Bilder)",
             f"Befunde        {t['findings']} ({t['merged']} davon von mehreren Methoden gefunden, "
             f"{t['entries']} Einträge in found_by)",
             f"Vermerke       {t['markers']} Verarbeitungsvermerke stehen als checks beim Bild"]
    if all_versions:
        lines.append("Versionen      alle (--all-versions), current_version kennzeichnet die jüngste")
    else:
        lines.append(f"Versionen      nur die jüngste je Bild bzw. Seite und Methode; {t['older_versions_left_out']} "
                     "ältere Beobachtungen ausgelassen (--all-versions nimmt sie mit)")
    if archive:
        lines.append(f"Bildarchiv     {settings.image_archive_dir}: {t['archived']} neu, {t['present']} schon vorhanden"
                     + (f", {t['missing']} Datei(en) fehlen" if t["missing"] else "")
                     + (f", {t['hash_mismatch']} mit falschem Hash" if t["hash_mismatch"] else ""))
    else:
        lines.append("Bildarchiv     nicht angelegt (--no-images); storage_ref fehlt")
    return "\n".join(lines)
