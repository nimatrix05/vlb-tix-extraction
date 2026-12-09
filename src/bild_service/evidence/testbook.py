"""Test the whole workflow for ONE book, from its name to the extracted evidence ('test-book').

    book name --VLB-TIX title search--> pick the hit (EAN) --discover--> product page + images
    --extract-all stages--> captures, hashes, OCR, similarity, filter, OCR rules (open questions),
    Gemini (answers the open questions), features, export --> one step-by-step Excel report

Everything runs in its own test folder (data/test_runs/<stamp>_<EAN>/ with its own database and images,
outputs/test_runs/<stamp>_<EAN>/ for the files), so:
  * the main database, images and NOVI exports are never changed;
  * nothing is cached from earlier runs: OCR and Gemini really run again for this book.
All gates stay as they are: VLB-TIX needs vlbtix_live_enabled + permission reference and your manual login;
Gemini needs gemini_enabled + permission reference + a 'yes' for this run (or --gemini-confirmed).
"""
from __future__ import annotations

import json
import sqlite3
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from typing import Callable

from ..config import Settings
from ..db import now
from ..util import log

TEST_DATA_DIR = "data/test_runs"
TEST_OUTPUT_DIR = "outputs/test_runs"

# OCR attribute with an open question -> Gemini attributes that answer it (same image)
RELATED = {
    "bestseller_claim": ("bestseller_claim",),
    "social_platform_mention": ("advertising_channel", "social_platform_mention", "social_account", "influencer"),
    "media_tie_in_mention": ("media_tie_in_mention", "advertising_channel", "event_mention", "campaign_mention"),
    "social_media_follower_count": ("social_media_follower_count", "social_account"),
    "comparison_title": ("comparison_title",),
}
MARKERS = ("gemini_no_findings", "image_unreadable", "gemini_no_accounts")


# ------------------------------------------------------------------------------------------------ helpers
def isolated_settings(settings: Settings, isbn: str, stamp: str, gemini_mode: str | None = None) -> Settings:
    """Same configuration, but database, images and outputs in a separate test folder."""
    base = f"{TEST_DATA_DIR}/{stamp}_{isbn}"
    return replace(settings, db_file=f"{base}/pipeline.db", images_dir=f"{base}/images",
                   outputs_dir=f"{TEST_OUTPUT_DIR}/{stamp}_{isbn}",
                   gemini_mode=gemini_mode or settings.gemini_mode,
                   feature_store_auto_push=False)          # test runs never go to the shared store


def format_hits(hits: list[dict]) -> str:
    lines = []
    for i, h in enumerate(hits, 1):
        bits = [h.get("title") or "?", f"von {h['author']}" if h.get("author") else "", h.get("publisher") or "",
                h.get("form") or h.get("format") or "", f"ET {h['release_date']}" if h.get("release_date") else "",
                "[Marketing]" if h.get("marketing") else "", " ".join(f"[{b}]" for b in h.get("badges") or []),
                "(backlist)" if h.get("backlist") else ""]
        lines.append(f"  {i:>2}. {h['ean']}  " + " | ".join(b for b in bits if b))
    if any(h.get("marketing") for h in hits):
        lines.append("\n  [Marketing] = die Buchseite hat Marketingmaterial: am besten zum Testen von OCR + Gemini.")
    return "\n".join(lines)


def choose_hit(hits: list[dict], pick: int | None, ask: Callable[[str], str], what: str = "test") -> dict | None:
    if pick is not None:
        if not 1 <= pick <= len(hits):
            raise ValueError(f"--pick {pick}: nur {len(hits)} Treffer")
        return hits[pick - 1]
    print(f"\nVLB-TIX hat {len(hits)} Buch/Bücher gefunden:\n{format_hits(hits)}\n")
    while True:
        a = ask(f"Nummer des Buchs für {'den Lauf' if what == 'run' else 'den Test'} (Enter = 1, q = abbrechen): ").strip().lower()
        if a in ("q", "quit", "n", "no", "nein", "abbrechen"):
            return None
        if a == "":
            return hits[0]
        if a.isdigit() and 1 <= int(a) <= len(hits):
            return hits[int(a) - 1]
        print(f"Bitte eine Zahl von 1 bis {len(hits)} eingeben.")


def add_book(conn: sqlite3.Connection, isbn: str, title: str | None, author: str | None,
             publisher: str | None) -> None:
    from ..books import book_id_for
    ts = now()
    conn.execute("INSERT OR IGNORE INTO books(book_id, isbn13, title, publisher, author, status, created_at, updated_at) "
                 "VALUES (?,?,?,?,?,?,?,?)", (book_id_for(isbn), isbn, title, publisher, author, "test_run", ts, ts))
    conn.commit()


def _discover(tsettings: Settings, tconn: sqlite3.Connection, isbn: str, debug: bool = False) -> dict:
    from ..sources.vlbtix_playwright import VlbTixPlaywrightSource
    return VlbTixPlaywrightSource(tsettings, debug=debug).discover(tconn, isbns=[isbn])


def _search(settings: Settings, query: str, debug: bool = False) -> list[dict]:
    from ..sources.vlbtix_playwright import search_products
    return search_products(settings, query, debug=debug)


# ------------------------------------------------------------------------------------------------ main
def run_test_book(main_conn: sqlite3.Connection, settings: Settings, query: str | None = None,
                  isbn: str | None = None, pick: int | None = None, gemini_mode: str | None = None,
                  gemini_confirmed: bool = False, debug: bool = False, ask: Callable[[str], str] = input,
                  searcher: Callable | None = None, discoverer: Callable | None = None,
                  extraction_kwargs: dict | None = None, stamp: str | None = None) -> dict:
    from .. import db as dbm
    from ..isbn import to_isbn13
    from .runner import run_extraction
    steps: list[dict] = []
    hit: dict = {}
    if gemini_mode and gemini_mode not in ("off", "ambiguous_only", "all_relevant"):
        raise ValueError("--gemini-mode muss off, ambiguous_only oder all_relevant sein")

    # 1) book name -> EAN
    if isbn:
        ean = to_isbn13(isbn)
        if not ean:
            raise ValueError(f"keine gültige ISBN/EAN: {isbn}")
        hit = {"ean": ean, "title": None, "author": None, "publisher": None}
        steps.append({"step": "1 Titelsuche", "result": "übersprungen (--isbn angegeben)", "details": ean})
    else:
        if not (query or "").strip():
            raise ValueError("einen Buchtitel angeben (z. B. test-book \"Titel Autorin\") oder --isbn")
        hits = searcher(settings, query.strip()) if searcher else _search(settings, query.strip(), debug=debug)
        steps.append({"step": "1 Titelsuche", "result": f"{len(hits)} Treffer für '{query.strip()}'",
                      "details": format_hits(hits)[:3000]})
        if not hits:
            return {"status": "no_hits", "search": query, "steps": steps,
                    "message": "VLB-TIX zeigt kein Buch für diesen Text. Weniger Wörter versuchen (nur den Titel), den Nachnamen der Autorin "
                               "/ des Autors oder --isbn."}
        hit = choose_hit(hits, pick, ask)
        if not hit:
            return {"status": "cancelled", "search": query, "steps": steps}
        ean = hit["ean"]
        steps.append({"step": "2 Auswahl", "result": f"{ean} - {hit.get('title') or '?'}",
                      "details": json.dumps({k: v for k, v in hit.items() if k not in ('text', 'not_titles')},
                                             ensure_ascii=False)})
    in_main = main_conn.execute("SELECT 1 FROM books WHERE isbn13=?", (ean,)).fetchone() is not None

    # 2) separate test folder with its own database
    stamp = stamp or datetime.now().strftime("%Y%m%d_%H%M%S")
    ts = isolated_settings(settings, ean, stamp, gemini_mode)
    for d in (ts.images_dir, ts.outputs_dir):
        ts.path(d).mkdir(parents=True, exist_ok=True)
    tconn = dbm.connect(ts.db_path)
    dbm.init_db(tconn)
    add_book(tconn, ean, hit.get("title") or (query.strip() if query and isbn else None), hit.get("author"),
             hit.get("publisher"))
    log.info("Testordner: %s (Hauptdatenbank unberührt)", ts.db_path.parent)
    run: dict = {"started_at": now(), "stamp": stamp, "isbn": ean, "search": query, "hit": hit,
                 "in_main_database": in_main, "gemini_mode": ts.gemini_mode, "steps": steps}
    try:
        # 3) VLB-TIX product page + images
        rep = discoverer(ts, tconn, ean) if discoverer else _discover(ts, tconn, ean, debug)
        run["discover"] = {k: v for k, v in rep.items() if k not in ("images", "relations")}
        steps.append({"step": "3 VLB-TIX-Seite + Bilder",
                      "result": f"gefunden={rep.get('found', 0)}, Bilder gespeichert={rep.get('images_saved', 0)}"
                                + (f", gestoppt: {rep['stopped_reason']}" if rep.get("stopped_reason") else ""),
                      "details": json.dumps(run["discover"], ensure_ascii=False, default=str)[:3000]})
        if rep.get("stopped_reason"):
            raise RuntimeError(rep["stopped_reason"])
        n_img = tconn.execute("SELECT COUNT(*) FROM images WHERE isbn13=?", (ean,)).fetchone()[0]
        if not n_img:
            run["status"] = "not_found" if not rep.get("found") else "no_images"
        else:
            # 4) all extraction stages, fresh (empty database = no cache)
            ext = run_extraction(tconn, ts, gemini_confirmed=gemini_confirmed, **(extraction_kwargs or {}))
            run["extraction"] = ext
            for st in ("captures", "hashes", "ocr", "similarity", "filter", "observe", "gemini", "features", "export"):
                if st in ext:
                    r = ext[st]
                    steps.append({"step": f"4 {st}", "result": _short(st, r), "seconds": r.get("seconds"),
                                  "details": json.dumps(r, ensure_ascii=False, default=str)[:3000]})
            run["status"] = ext.get("status", "completed")
    except Exception as e:
        run["status"] = "failed"
        run["error"] = f"{type(e).__name__}: {e}"
        log.error("Testlauf fehlgeschlagen: %s", run["error"])
    run["finished_at"] = now()
    path = write_report(tconn, ts, ean, run)
    summary = book_summary(tconn, ts, ean)
    tconn.close()
    return {"status": run["status"], "isbn": ean, "title": summary["title"], "author": summary["author"],
            "in_main_database": in_main, "test_folder": str(ts.db_path.parent), "report": str(path),
            **({"error": run["error"]} if run.get("error") else {}), "summary": summary["counts"]}


def _short(stage: str, r: dict) -> str:
    keep = {k: v for k, v in r.items() if k != "seconds" and not isinstance(v, (dict, list))}
    if stage == "ocr" and isinstance(r.get("main"), dict):
        keep = {k: v for k, v in r["main"].items() if not isinstance(v, (dict, list))}
    if stage == "export":
        n = r.get("novi") or {}
        keep = {"novi_file": n.get("file"), "novi_rows": n.get("rows"), "evidence": "written"}
    return ", ".join(f"{k}={v}" for k, v in keep.items())[:300]


# ------------------------------------------------------------------------------------------------ report
def _val(vj) -> str:
    if vj is None:
        return ""
    try:
        v = json.loads(vj)
    except (TypeError, ValueError):
        return str(vj)
    if isinstance(v, list):
        return ", ".join(str(x) for x in v)
    if isinstance(v, dict):
        return json.dumps(v, ensure_ascii=False)
    return str(v)


def book_summary(conn: sqlite3.Connection, settings: Settings, isbn: str) -> dict:
    b = conn.execute("SELECT title, author, publisher FROM books WHERE isbn13=?", (isbn,)).fetchone()
    info = conn.execute("SELECT release_date, series_name, volume, price_eur, availability FROM book_vlbtix_info "
                        "WHERE isbn13=?", (isbn,)).fetchone()
    q = lambda sql, *a: conn.execute(sql, a).fetchone()[0]   # noqa: E731
    counts = {
        "images": q("SELECT COUNT(*) FROM images WHERE isbn13=?", isbn),
        "ocr_read": q("SELECT COUNT(DISTINCT o.sha256) FROM ocr_results o JOIN images i ON i.sha256=o.sha256 "
                      "WHERE i.isbn13=? AND o.status='completed'", isbn),
        "ocr_findings": q("SELECT COUNT(*) FROM observations WHERE isbn13=? AND extraction_method='ocr_rule'", isbn),
        "open_questions": q("SELECT COUNT(*) FROM observations WHERE isbn13=? AND extraction_method='ocr_rule' "
                            "AND ambiguity IS NOT NULL", isbn),
        "page_fields": q("SELECT COUNT(*) FROM observations WHERE isbn13=? AND extraction_method='page_structure'", isbn),
        "gemini_images_sent": q("SELECT COUNT(DISTINCT sha256) FROM api_usage WHERE provider='google'"),
        "gemini_findings": q(f"SELECT COUNT(*) FROM observations WHERE isbn13=? AND extraction_method='gemini' AND "
                             f"attribute NOT IN ({','.join('?' * len(MARKERS))})", isbn, *MARKERS),
        "gemini_cost_usd": round(q("SELECT COALESCE(SUM(cost_usd),0) FROM api_usage WHERE provider='google'"), 4),
        "feature_values": q("SELECT COUNT(*) FROM feature_values WHERE isbn13=?", isbn),
    }
    return {"title": b["title"] if b else None, "author": b["author"] if b else None,
            "publisher": b["publisher"] if b else None, "info": dict(info) if info else {}, "counts": counts}


def _image_rows(conn, settings, isbn):
    from .captures import section_of
    from .gemini_observe import open_questions
    from .observations import load_lexicon
    from .ocr import best_ocr
    from .relevance import load_policy
    pol = load_policy(settings)["version"]
    mv = load_lexicon(settings).version + "|" + settings.ocr_params_version
    sent = {r[0] for r in conn.execute("SELECT DISTINCT sha256 FROM api_usage WHERE provider='google'")}
    rows, text_rows, questions = [], [], {}
    for img in conn.execute("SELECT image_id, sha256, width, height, format, local_path, rights_note FROM images "
                            "WHERE isbn13=? ORDER BY image_id", (isbn,)).fetchall():
        d = conn.execute("SELECT decision, reasons_json FROM image_filter_decisions WHERE isbn13=? AND image_id=? AND "
                         "policy_version=?", (isbn, img["image_id"], pol)).fetchone()
        o = best_ocr(conn, settings, img["sha256"])
        decision = d["decision"] if d else ""
        qs = open_questions(conn, settings, isbn, img["image_id"], decision, o, mv) if d else []
        questions[img["image_id"]] = qs
        g = [r[0] for r in conn.execute("SELECT attribute FROM observations WHERE isbn13=? AND image_id=? AND "
                                        "extraction_method='gemini'", (isbn, img["image_id"]))]
        if img["sha256"] in sent or g:
            n = len([a for a in g if a not in MARKERS])
            gres = ("unlesbar" if "image_unreadable" in g else f"{n} Befund(e)" if n else "geantwortet: nichts zu melden")
            gsent = "ja"
        else:
            gsent = "nein"
            gres = ("Gemini aus" if settings.gemini_mode == "off" else
                    f"herausgefiltert ({decision})" if decision in ("archive", "reuse") else
                    "keine offene Frage (ambiguous_only)" if settings.gemini_mode == "ambiguous_only" and not qs else
                    "OCR reicht, keine offene Frage" if decision == "ocr_only" and not qs else "nicht gesendet")
        reasons = ""
        if d and d["reasons_json"]:
            try:
                reasons = "; ".join(str(x) for x in json.loads(d["reasons_json"]))
            except ValueError:
                reasons = d["reasons_json"]
        path = settings.path(settings.images_dir) / (img["local_path"] or "")
        rows.append([img["image_id"], section_of(img["rights_note"]), f"{img['width']}x{img['height']}", img["format"],
                     decision, reasons[:300], o["word_count"] if o else None,
                     round(o["mean_score"], 3) if o and o["mean_score"] is not None else None,
                     o["engine"] if o else "", len(qs), " | ".join(qs)[:500], gsent, gres, str(path)])
        text_rows.append([img["image_id"], o["word_count"] if o else None, (o["full_text"] or "") if o else ""])
    return rows, text_rows, questions


def write_report(conn: sqlite3.Connection, settings: Settings, isbn: str, run: dict) -> Path:
    from .authors import _write
    from .gemini_observe import QUESTIONS
    s = book_summary(conn, settings, isbn)
    img_rows, text_rows, questions = _image_rows(conn, settings, isbn)

    ocr_rows, open_rows = [], []
    gem = conn.execute("SELECT image_id, attribute, value_json, reference_level, applies_to_current_book, raw_text, "
                       "evidence_json FROM observations WHERE isbn13=? AND extraction_method='gemini' "
                       "ORDER BY image_id, observation_id", (isbn,)).fetchall()
    gem_by_img: dict[str, list] = {}
    for g in gem:
        gem_by_img.setdefault(g["image_id"], []).append(g)
    for o in conn.execute("SELECT image_id, extraction_method, attribute, value_json, ambiguity, raw_text, "
                          "reference_level FROM observations WHERE isbn13=? AND extraction_method IN "
                          "('ocr_rule','page_structure') AND attribute <> 'ocr_word_count' "
                          "ORDER BY extraction_method, image_id, observation_id",
                          (isbn,)).fetchall():
        q = QUESTIONS.get(o["ambiguity"], "Clarify: {attribute} = {value}").format(
            attribute=o["attribute"], value=_val(o["value_json"])) if o["ambiguity"] else ""
        ocr_rows.append([o["image_id"] or "(page)", o["extraction_method"], o["attribute"], _val(o["value_json"]),
                         o["ambiguity"] or "", q, (o["raw_text"] or "")[:300], o["reference_level"] or ""])
        if o["ambiguity"]:
            open_rows.append(_resolve(o["image_id"], o["attribute"], _val(o["value_json"]), q,
                                      (o["raw_text"] or "")[:200], gem_by_img.get(o["image_id"], []), settings))
    for img, qs in questions.items():          # image-level questions (unreliable OCR, little text)
        for q in qs:
            if q in (QUESTIONS["low_ocr"], QUESTIONS["little_text"]):
                open_rows.append(_resolve(img, "(whole image)", "", q, "", gem_by_img.get(img, []), settings,
                                          related=False))
    gem_rows = [[g["image_id"], _image_type(g["evidence_json"]), g["attribute"], _val(g["value_json"]),
                 g["reference_level"] or "", {1: "yes", 0: "no"}.get(g["applies_to_current_book"], ""),
                 (g["raw_text"] or "")[:400]] for g in gem]
    feat_rows = [[f["feature"], f["version"], _val(f["value_json"]), f["status"], f["capture_date"],
                  f["evidence_ids_json"] or ""] for f in conn.execute(
        "SELECT feature, version, value_json, status, capture_date, evidence_ids_json FROM feature_values "
        "WHERE isbn13=? ORDER BY feature", (isbn,))]
    step_rows = [[x["step"], x.get("result", ""), x.get("seconds"), x.get("details", "")] for x in run["steps"]]

    c, info, d = s["counts"], s["info"], run.get("discover") or {}
    resolved = sum(1 for r in open_rows if r[5] == "answered by Gemini")
    feats = run.get("extraction", {}).get("features", {})
    novi = (run.get("extraction", {}).get("export", {}) or {}).get("novi", {}) or {}
    readme = [
        ["What this is", "A test of the whole workflow for ONE book: VLB-TIX title search -> product page + images -> "
                         "OCR -> rules (open questions) -> Gemini answers the open questions -> features -> export. "
                         "Separate test folder with its own database: main data and NOVI exports are not changed, "
                         "nothing was reused from earlier runs."],
        ["Status", run.get("status", "") + (f" - {run['error']}" if run.get("error") else "")],
        ["Book", f"{s['title'] or '?'} | {s['author'] or '?'} | {s['publisher'] or '?'}"],
        ["EAN", isbn],
        ["Release date (VLB-TIX)", info.get("release_date") or "-"],
        ["Series / price / availability", f"{info.get('series_name') or '-'} {info.get('volume') or ''} | "
                                          f"{info.get('price_eur') or '-'} EUR | {info.get('availability') or '-'}"],
        ["Search text", run.get("search") or "(--isbn)"],
        ["Already in main lists?", "yes" if run.get("in_main_database") else "no"],
        ["1-3 VLB-TIX", f"found={d.get('found', 0)}, images saved={d.get('images_saved', 0)}, "
                        f"duplicates={d.get('images_duplicate', 0)}, rejected={d.get('images_rejected', 0)}"],
        ["4 OCR", f"{c['ocr_read']} of {c['images']} images read"],
        ["4 OCR rules", f"{c['ocr_findings']} findings, {c['open_questions']} with an open question; "
                        f"{c['page_fields']} fields from the page text"],
        ["4 Gemini", f"mode {run.get('gemini_mode')}: {c['gemini_images_sent']} image(s) sent, "
                     f"{c['gemini_findings']} findings, ${c['gemini_cost_usd']}"],
        ["Open questions answered", f"{resolved} of {len(open_rows)} (tab Open_Questions)"],
        ["4 Features", f"{c['feature_values']} values" + (f" - {feats['message']}" if feats.get("message") else "")],
        ["4 Export", (f"{novi.get('file')} ({novi.get('rows', 0)} rows)" if novi.get("file") else "-")
                     + (" - NOVI rows need an ASIN; a book found by title search has none, so see tab Features"
                        if novi.get("skipped_without_asin") else "")],
        ["Test folder", str(settings.db_path.parent)],
        ["Started / finished", f"{run.get('started_at', '')} / {run.get('finished_at', '')}"],
        ["Tabs", "Steps - Images - OCR_Text - OCR_Findings - Gemini_Answers - Open_Questions - Features"],
    ]
    sheets = [
        ("Steps", ["Step", "Result", "Seconds", "Details"], step_rows, {"maxw": {"Details": 90, "Result": 70}}),
        ("Images", ["Image", "Section", "Size", "Format", "Filter decision", "Filter reasons", "OCR words",
                    "OCR score", "OCR engine", "Open questions", "Questions for Gemini", "Sent to Gemini",
                    "Gemini result", "Image file"], img_rows,
         {"links": {"Image file": lambda r: r[13]}, "maxw": {"Questions for Gemini": 60, "Image file": 60}}),
        ("OCR_Text", ["Image", "Words", "OCR text"], text_rows, {"maxw": {"OCR text": 120}}),
        ("OCR_Findings", ["Image", "Method", "Attribute", "Value", "Open question", "Question for Gemini", "Text",
                          "Reference level"], ocr_rows, {}),
        ("Gemini_Answers", ["Image", "Image type", "Attribute", "Value", "Reference level", "Applies to this book",
                            "Evidence text"], gem_rows, {"maxw": {"Evidence text": 80}}),
        ("Open_Questions", ["Image", "OCR attribute", "OCR value", "Question", "OCR text", "Status",
                            "Gemini answer (attribute = value -> reference «evidence»)"], open_rows,
         {"maxw": {"Gemini answer (attribute = value -> reference «evidence»)": 90}}),
        ("Features", ["Feature", "Version", "Value", "Status", "Capture date", "Evidence ids"], feat_rows
         or [["(none)", "", "", feats.get("message") or "no feature values", "", ""]], {}),
    ]
    path = settings.path(settings.outputs_dir) / f"test_book_{isbn}_{run.get('stamp', '')}.xlsx"
    return _write(path, readme, sheets, readme_title="Summary")


def _image_type(ev) -> str:
    try:
        return (json.loads(ev or "{}") or {}).get("image_type") or ""
    except ValueError:
        return ""


def _resolve(img, attr, value, question, text, gem_rows, settings, related: bool = True) -> list:
    if not gem_rows:
        status = "Gemini off" if settings.gemini_mode == "off" else "not sent to Gemini"
        return [img, attr, value, question, text, status, ""]
    real = [g for g in gem_rows if g["attribute"] not in MARKERS]
    match = [g for g in real if not related or g["attribute"] in RELATED.get(attr, (g["attribute"],))]
    if related and attr not in RELATED:
        match = real
    if any(g["attribute"] == "image_unreadable" for g in gem_rows):
        status = "Gemini: image unreadable"
    elif match:
        status = "answered by Gemini"
    else:
        status = "Gemini saw the image - nothing on this point"
    ans = " | ".join(f"{g['attribute']} = {_val(g['value_json'])}"
                     + (f" -> {g['reference_level']}" if g["reference_level"] else "")
                     + (f" «{(g['raw_text'] or '')[:80]}»" if g["raw_text"] else "") for g in match)
    return [img, attr, value, question, text, status, ans[:1000]]
