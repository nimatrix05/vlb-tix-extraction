"""Export the data set behind the image features - for teammates (e.g. text extraction from VLB-TIX pages).

`python -m bild_service export-dataset` writes outputs/dataset_handover.xlsx (+ CSVs in outputs/dataset_handover/):
  README | Books | Image findings | Category map | Features | Book features (wide)
No images, no session tokens, no sales/order figures from the weekly Excel (the sales band is included only
for the discovery sample and marked as sampling information, never a feature).
"""
from __future__ import annotations

import json
import sqlite3

from .config import Settings
from .db import now
from .util import write_csv, write_xlsx


def _category_map(conn: sqlite3.Connection) -> tuple[dict, str]:
    """attribute -> (category, subcategory, preferred) from the approved taxonomy, else the latest proposal."""
    rows = conn.execute("SELECT attribute, category, subcategory FROM attribute_mappings WHERE version="
                        "(SELECT MAX(version) FROM attribute_mappings)").fetchall()
    if rows:
        return {r[0]: (r[1], r[2] or "", "") for r in rows}, "approved taxonomy"
    raw = conn.execute("SELECT raw_json, proposal_id FROM taxonomy_proposals ORDER BY proposal_id DESC LIMIT 1").fetchone()
    if not raw:
        return {}, "no taxonomy yet"
    p = json.loads(raw[0])
    pref = {s: g.get("preferred", "") for g in p.get("synonym_groups") or [] for s in g.get("synonyms") or []}
    out = {}
    for c in p.get("categories") or []:
        for a in c.get("attributes") or []:
            out[a] = (c["name"], "", pref.get(a, ""))
        for s in c.get("subcategories") or []:
            for a in s.get("attributes") or []:
                out[a] = (c["name"], s["name"], pref.get(a, ""))
    return out, f"taxonomy proposal {raw[1]} (not yet approved)"


def export_dataset(conn: sqlite3.Connection, settings: Settings) -> dict:
    cmap, cmap_src = _category_map(conn)
    analysed = {r[0] for r in conn.execute("SELECT DISTINCT isbn13 FROM extractions WHERE is_current=1")}
    sample = {r[0]: r for r in conn.execute("SELECT isbn13, role, band FROM sample_books")}
    preview = {}
    for r in conn.execute("SELECT isbn13, preview_name, preview_date FROM preview_memberships WHERE kind='preview'"):
        preview.setdefault(r[0], []).append(f"{r[1]} ({r[2]})" if r[2] else r[1])
    cover_title = {}                                   # weekly Excel has no title column -> title read from the cover
    for r in conn.execute("""SELECT f.isbn13, f.value, COUNT(*) n FROM findings f JOIN extractions e
                             ON e.extraction_id=f.extraction_id AND e.is_current=1
                             WHERE f.attribute='book_title' GROUP BY 1, 2 ORDER BY n DESC"""):
        cover_title.setdefault(r[0], (r[1] or "").strip('"'))
    n_img = dict(conn.execute("SELECT isbn13, COUNT(*) FROM extractions WHERE is_current=1 GROUP BY 1").fetchall())
    books = []
    for b in conn.execute("""SELECT b.isbn13, b.asin, b.title, b.author, b.publisher, b.publication_date,
                                    l.status, l.product_page, v.series_name, v.volume, v.price_eur, v.availability
                             FROM books b LEFT JOIN vlbtix_lookups l ON l.isbn13=b.isbn13
                             LEFT JOIN book_vlbtix_info v ON v.isbn13=b.isbn13 ORDER BY b.isbn13"""):
        isbn = b[0]
        s = sample.get(isbn)
        if isbn not in analysed and not (s and s["role"] == "chosen"):
            continue                                   # only books that were analysed or are in the sample
        books.append([isbn, b[1] or "", b[2] or cover_title.get(isbn, ""), b[3] or "", b[4] or "", b[5] or "", b[6] or "not checked",
                      b[7] or "", b[8] or "", b[9] or "", b[10] if b[10] is not None else "", b[11] or "",
                      "yes" if isbn in analysed else "no", n_img.get(isbn, 0),
                      s["role"] if s else "", s["band"] if s else "", " | ".join(preview.get(isbn, [])[:3])])
    findings = []
    for r in conn.execute("""SELECT f.isbn13, f.image_id, e.image_type, f.attribute, f.value, f.evidence, f.evidence_type,
                                    e.batch_id, i.downloaded_at, e.created_at, e.needs_review, e.review_reason
                             FROM findings f JOIN extractions e ON e.extraction_id=f.extraction_id AND e.is_current=1
                             LEFT JOIN images i ON i.isbn13=f.isbn13 AND i.image_id=f.image_id
                             ORDER BY f.isbn13, f.image_id, f.finding_id"""):
        cat, sub, pref = cmap.get(r[3], ("", "", ""))
        try:
            v = json.loads(r[4]) if r[4] else ""
            v = "; ".join(map(str, v)) if isinstance(v, list) else v
        except (ValueError, TypeError):
            v = r[4]
        findings.append([r[0], r[1], r[2] or "", cat, sub, r[3], pref, v, r[5] or "", r[6] or "", r[7], r[8] or "", r[9] or "",
                         "yes" if r[10] else "no", r[11] or ""])
    cat_rows = sorted({(c, s, a, p) for a, (c, s, p) in cmap.items()})

    from .features import FEATURES, SELECTION
    feat_rows = [[f.name, SELECTION.get(f.name, ("", "", ""))[0], f.description, f.ftype, " / ".join(map(str, f.levels)),
                  f.subcategory, ", ".join(f.attrs), f.before_release, SELECTION.get(f.name, ("", "", ""))[1],
                  SELECTION.get(f.name, ("", "", ""))[2], f.aggregation] for f in FEATURES]
    run = conn.execute("SELECT MAX(run_id) FROM feature_runs").fetchone()[0]
    wide_head, wide = ["EAN"], []
    if run:
        names = [f.name for f in FEATURES]
        vals = {}
        for r in conn.execute("SELECT isbn13, feature, value FROM book_features WHERE run_id=?", (run,)):
            vals.setdefault(r[0], {})[r[1]] = json.loads(r[2]) if r[2] else None
        wide_head = ["EAN"] + names
        for isbn in sorted(vals):
            wide.append([isbn] + [("yes" if v is True else "no" if v is False else v) for v in
                                  (vals[isbn].get(n) for n in names)])

    readme = [
        ["Created", now()],
        ["Purpose", "Data set behind the image features - basis for deriving the same features from TEXT on vlbtix.de"],
        ["Books", f"{len(books)} books: all books with analysed images + all chosen sample books. Key = EAN (isbn13); ASIN for joining with the Novi model"],
        ["VLB-TIX page", "product page address without session tokens - open it while logged in to VLB-TIX"],
        ["Image findings", f"{len(findings)} rows: one per extracted fact (attribute, value, evidence, evidence_type) with image type and timestamps"],
        ["Category map", f"attribute -> category / subcategory ({cmap_src}); 'preferred' = use this name instead (synonym)"],
        ["Features", "feature definitions incl. recommendation (core/test/overlap/exclude/control) and which attributes feed them"],
        ["Book features (wide)", f"feature values per book from the latest build-features run ({'run ' + str(run) if run else 'not run yet'})"],
        ["Sales band", "ONLY used to draw a balanced sample (Top/Good/Normal/Bad) - never use it as a feature"],
        ["Suggested text workflow", "1) take the text of each book's VLB-TIX page (blurb, marketing text, Vorschau entries) 2) extract findings with the SAME attribute names (Category map) 3) compare per book with 'Image findings' 4) feed the features in the 'Features' tab"],
        ["Not included", "images (licensed), session/login data, order/forecast figures from the weekly Excel"],
    ]
    out = settings.path(settings.outputs_dir)
    books_head = ["EAN", "ASIN", "Title (book list, else read from cover)", "Author", "Publisher", "Publication date", "VLB-TIX status", "VLB-TIX product page",
                  "Series (VLB-TIX)", "Volume", "Price EUR (VLB-TIX)", "Availability", "Images analysed", "N images analysed",
                  "Sample role", "Sales band (sampling only)", "Publisher previews (Vorschau)"]
    find_head = ["EAN", "Image", "Image type", "Category", "Subcategory", "Attribute", "Preferred name", "Value",
                 "Evidence", "Evidence type", "Batch", "Image captured at", "Extracted at",
                 "Image needs review", "Image review reason"]
    feat_head = ["Feature", "Recommendation", "Description", "Type", "Levels", "From subcategory", "Attributes used",
                 "Before release", "Overlap with Novi", "Rationale", "Aggregation"]
    path = write_xlsx(out / "dataset_handover.xlsx", [
        ("README", ["Item", "Content"], readme), ("Books", books_head, books), ("Image findings", find_head, findings),
        ("Category map", ["Category", "Subcategory", "Attribute", "Preferred name"], [list(r) for r in cat_rows]),
        ("Features", feat_head, feat_rows), ("Book features (wide)", wide_head, wide)])
    csv_dir = out / "dataset_handover"
    csv_dir.mkdir(parents=True, exist_ok=True)
    write_csv(csv_dir / "books.csv", books_head, books)
    write_csv(csv_dir / "image_findings.csv", find_head, findings)
    write_csv(csv_dir / "category_map.csv", ["category", "subcategory", "attribute", "preferred_name"], [list(r) for r in cat_rows])
    write_csv(csv_dir / "features.csv", feat_head, feat_rows)
    write_csv(csv_dir / "book_features_wide.csv", wide_head, wide)
    return {"file": str(path), "csv_folder": str(csv_dir), "books": len(books), "findings": len(findings),
            "attributes_mapped": len(cat_rows), "category_map_source": cmap_src, "feature_run": run}
