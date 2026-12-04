"""run-book: ONE book by ASIN, ISBN or title -> VLB-TIX images -> facts -> shared fact store (main database).

    ASIN / ISBN / title --> book on your list (added if new)
      --> VLB-TIX visit: product page + images (a new visit = a new snapshot DATE in the store)
      --> extraction for THIS book only: OCR, word rules, Gemini (other books' open images are not sent)
      --> push to the fact store (plus anything else still queued) --> short readable summary

Unlike test-book this works in the MAIN database and its facts are stored in the fact store. The usual gates apply:
your manual VLB-TIX login (vlbtix_live_enabled + permission reference), the Gemini settings in config.json (and a
'yes' before images are sent, unless --gemini-confirmed), and the token in FEATURE_STORE_TOKEN.
Nothing is invented: an ASIN is stored only if you gave it or it is already on your list.
"""
from __future__ import annotations

import json
import re
import sqlite3
from dataclasses import replace
from datetime import date, datetime
from typing import Callable

from ..config import Settings
from ..db import now
from ..util import log

EXTRACT_STAGES = ["captures", "hashes", "ocr", "similarity", "filter", "observe", "gemini"]
OUT_DIR = "run_book"
_METHOD_LABEL = {"ocr_rule": "OCR", "gemini": "Gemini", "page_structure": "page"}
_REF_LABEL = {"current_book": "this book", "unknown": "unclear who", "author": "the author",
              "series": "the series", "publisher": "the publisher", "earlier_book": "an earlier book",
              "comparison_title": "another title"}


# ------------------------------------------------------------------------------------------------ input -> ids
def resolve_ids(conn: sqlite3.Connection, asin: str | None = None, isbn: str | None = None) -> tuple[str, str | None]:
    """(ISBN-13, ASIN or None). A print-book ASIN is its ISBN-10; other ASINs (B0...) only via your book list."""
    from ..isbn import isbn10_to_13, to_isbn13
    a = (asin or "").strip().upper().replace("-", "") or None
    ean = None
    if isbn:
        ean = to_isbn13(isbn)
        if not ean:
            raise ValueError(f"not a valid ISBN/EAN: {isbn}")
    if a:
        if not re.fullmatch(r"[0-9A-Z]{10}", a):
            raise ValueError(f"an ASIN has 10 letters/digits: {asin}")
        from_asin = isbn10_to_13(a)
        if from_asin:
            if ean and ean != from_asin:
                raise ValueError(f"ASIN {a} belongs to ISBN {from_asin}, not to {ean}")
            ean = from_asin
        elif not ean:
            row = conn.execute("SELECT isbn13 FROM books WHERE asin=?", (a,)).fetchone()
            if not row:
                raise ValueError(f"ASIN {a} is not an ISBN-10 (e.g. an e-book or non-book product) and is not on "
                                 "your book list. VLB-TIX finds books by ISBN: give --isbn or the title.")
            ean = row[0]
    if not ean:
        raise ValueError('give --asin, --isbn or a title, e.g. run-book --asin 3498007122')
    if not a:
        row = conn.execute("SELECT asin FROM books WHERE isbn13=?", (ean,)).fetchone()
        a = row[0] if row and row[0] else None
    return ean, a


def _iso(d: str | None) -> str | None:
    if not d:
        return None
    for fmt in ("%d.%m.%Y", "%Y-%m-%d"):
        try:
            return datetime.strptime(d.strip()[:10], fmt).date().isoformat()
        except ValueError:
            continue
    return None


def ensure_book(conn: sqlite3.Connection, ean: str, asin: str | None, meta: dict) -> tuple[str | None, list[str]]:
    """Add the book if new; fill only EMPTY fields (never overwrite). Returns (ASIN used, notes)."""
    from ..books import book_id_for
    notes: list[str] = []
    ts = now()
    from ..sources.vlbtix_playwright import looks_like_ui_text
    meta = {k: meta.get(k) for k in ("title", "author", "publisher", "publication_date") if meta.get(k)}
    if looks_like_ui_text(meta.get("title")):
        meta.pop("title")
    row = conn.execute("SELECT asin, title, author, publisher, publication_date FROM books WHERE isbn13=?",
                       (ean,)).fetchone()
    if not row:
        conn.execute("INSERT INTO books(book_id, isbn13, asin, title, author, publisher, publication_date, status, "
                     "created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                     (book_id_for(ean), ean, asin, meta.get("title"), meta.get("author"), meta.get("publisher"),
                      meta.get("publication_date"), "new", ts, ts))
        conn.commit()
        return asin, ["added to your book list"]
    junk = looks_like_ui_text(row["title"])            # e.g. 'Zum Premium-Zugang' written by run-book on 04.12.
    sets = {k: v for k, v in meta.items() if not row[k] or (k == "title" and junk)}
    if junk and "title" not in sets:
        sets["title"] = None                            # never keep page link text as a title
    if junk:
        notes.append(f"replaced the wrong title '{row['title']}' (page link text)")
    if asin and not row["asin"]:
        sets["asin"] = asin
    elif asin and row["asin"] != asin:
        notes.append(f"ASIN {asin} differs from the one on your list ({row['asin']}) - kept the list value")
        asin = row["asin"]
    else:
        asin = asin or row["asin"]
    if sets:
        conn.execute(f"UPDATE books SET {', '.join(f'{k}=?' for k in sets)}, updated_at=? WHERE isbn13=?",
                     (*sets.values(), ts, ean))
        conn.commit()
        filled = [k for k, v in sets.items() if v is not None]
        if filled:
            notes.append("filled empty field(s): " + ", ".join(filled))
    return asin, notes


# ------------------------------------------------------------------------------------------------ VLB-TIX
def _search(settings: Settings, query: str, debug: bool = False) -> list[dict]:
    from ..sources.vlbtix_playwright import search_products
    return search_products(settings, query, debug=debug)


def _discover(settings: Settings, conn: sqlite3.Connection, ean: str, debug: bool = False) -> dict:
    from ..sources.vlbtix_playwright import VlbTixPlaywrightSource
    return VlbTixPlaywrightSource(settings, debug=debug).discover(conn, isbns=[ean])


def _meta_from_hit(h: dict) -> dict:
    return {"title": h.get("title"), "author": h.get("author"), "publisher": h.get("publisher"),
            "publication_date": _iso(h.get("release_date"))}


def _needs_login(msg: str) -> bool:
    return "vlbtix-login" in (msg or "") or "not logged in" in (msg or "").lower()


# ------------------------------------------------------------------------------------------------ main
def run_book(conn: sqlite3.Connection, settings: Settings, asin: str | None = None, isbn: str | None = None,
             query: str | None = None, pick: int | None = None, force_visit: bool = False, no_visit: bool = False,
             gemini_mode: str | None = None, gemini_confirmed: bool = False, push_enabled: bool = True,
             url: str | None = None, ocr_workers: int | None = None, debug: bool = False,
             ask: Callable[[str], str] = input, searcher: Callable | None = None, discoverer: Callable | None = None,
             store_client=None, extraction_kwargs: dict | None = None, today: str | None = None) -> dict:
    import httpx

    from .push_store import TABLES as ps_tables
    from .push_store import StoreError, check_url, push, read_token, store_id
    from .runner import run_extraction
    from .testbook import choose_hit
    if force_visit and no_visit:
        raise ValueError("--force-visit and --no-visit exclude each other")
    if gemini_mode:
        if gemini_mode not in ("off", "ambiguous_only", "all_relevant"):
            raise ValueError("--gemini-mode must be off, ambiguous_only or all_relevant")
        settings = replace(settings, gemini_mode=gemini_mode)
    search = searcher or (lambda s, q: _search(s, q, debug))
    discover = discoverer or (lambda s, c, e: _discover(s, c, e, debug))
    today = today or date.today().isoformat()
    res: dict = {"status": "started", "started_at": now(), "notes": []}

    # 0) the store must be reachable in principle BEFORE anything is scraped
    store_url = None
    if push_enabled:
        try:
            store_url = check_url(settings, url)
            read_token()
        except StoreError as e:
            raise StoreError(f"{e} - or add --no-push to only scrape and extract") from None

    # 1) which book
    meta: dict = {}
    if asin or isbn:
        ean, a = resolve_ids(conn, asin, isbn)
    else:
        if not (query or "").strip():
            raise ValueError('give --asin, --isbn or a title, e.g. run-book --asin 3498007122')
        hits = search(settings, query.strip())
        if not hits:
            return res | {"status": "no_hits", "summary_text": f"VLB-TIX shows no book for '{query.strip()}'. "
                          "Try fewer words, the author's surname, --isbn or --asin."}
        hit = choose_hit(hits, pick, ask, what="run")
        if not hit:
            return res | {"status": "cancelled", "summary_text": "cancelled - nothing was changed"}
        ean, a = resolve_ids(conn, None, hit["ean"])
        meta = _meta_from_hit(hit)
    res["isbn13"] = ean

    # 2) title etc. for a book without them (one search on VLB-TIX, same query discover uses)
    from ..sources.vlbtix_playwright import looks_like_ui_text
    row = conn.execute("SELECT title FROM books WHERE isbn13=?", (ean,)).fetchone()
    if not meta and not no_visit and (not row or not row["title"] or looks_like_ui_text(row["title"])):
        try:
            meta = next((_meta_from_hit(h) for h in search(settings, ean) if h.get("ean") == ean), {})
        except Exception as e:     # title lookup is a bonus; a stopped session is reported, anything else ignored
            if _needs_login(str(e)):
                return _finish(conn, settings, res | {"status": "needs_login", "error": str(e)}, ean, a, None)
            log.warning("%s: title lookup skipped (%s)", ean, type(e).__name__)
    a, notes = ensure_book(conn, ean, a, meta)
    res["asin"] = a
    res["notes"] += notes

    # 3) VLB-TIX visit (new capture) unless already visited today / --no-visit
    last = conn.execute("SELECT MAX(capture_date) FROM captures WHERE isbn13=?", (ean,)).fetchone()[0]
    if no_visit:
        if not conn.execute("SELECT 1 FROM images WHERE isbn13=? LIMIT 1", (ean,)).fetchone():
            return _finish(conn, settings, res | {"status": "no_images", "error": "--no-visit, but no images of "
                                                  "this book are saved yet - run without --no-visit"}, ean, a, None)
        res["visit"] = {"done": False, "why": "--no-visit: using the images saved earlier"}
    elif last == today and not force_visit:
        res["visit"] = {"done": False, "why": "already visited today, reused (--force-visit for a new visit)"}
    else:
        rep = discover(settings, conn, ean)
        res["visit"] = {"done": True, **{k: rep.get(k) for k in ("found", "images_saved", "images_duplicate",
                                                                 "images_rejected", "images_failed")}}
        if rep.get("stopped_reason"):
            st = "needs_login" if _needs_login(rep["stopped_reason"]) else "stopped"
            return _finish(conn, settings, res | {"status": st, "error": rep["stopped_reason"]}, ean, a, None)
        if not rep.get("found"):
            return _finish(conn, settings, res | {"status": "not_found", "error": "VLB-TIX shows no page for this "
                                                  "ISBN (or the page does not show it)"}, ean, a, None)

    # 4) extraction for THIS book (other books' open OCR/Gemini work is left alone)
    ext = run_extraction(conn, settings, stages=EXTRACT_STAGES, isbns=[ean], gemini_confirmed=gemini_confirmed,
                         ocr_workers=ocr_workers, **(extraction_kwargs or {}))
    res["extraction"] = {k: ext.get(k) for k in ("ocr", "gemini", "status")}
    if ext.get("status") != "completed":
        return _finish(conn, settings, res | {"status": "paused", "error": "extraction paused - run again"}, ean, a,
                       None)

    # 5) into the fact store
    if not push_enabled:
        res["status"] = "extracted"
        return _finish(conn, settings, res, ean, a, None)
    def sent_rows() -> dict[int, str]:
        conn.executescript(ps_tables)
        return dict(conn.execute(
            "SELECT s.observation_id, s.status FROM store_push_facts s JOIN observations o ON "
            "o.observation_id=s.observation_id WHERE s.store=? AND o.isbn13=?", (store_id(store_url), ean)))
    try:
        before = sent_rows()
        pr = push(conn, settings, client=store_client, url=store_url)
        res["push"] = {k: v for k, v in pr.items() if k not in ("sample", "left_out")}
        now_sent = [st for oid, st in sent_rows().items() if oid not in before]
        res["push_this_book"] = {"new": now_sent.count("accepted"), "duplicate": now_sent.count("duplicate"),
                                 "rejected": now_sent.count("rejected"),
                                 "already_in_store": sum(st in ("accepted", "duplicate") for st in before.values())}
        res["status"] = "stored" if not res["push_this_book"]["rejected"] else "stored_with_rejections"
    except (StoreError, httpx.HTTPError, OSError) as e:   # store down, token refused: extraction kept, facts queued
        res["push"] = {"error": f"{type(e).__name__}: {str(e)[:300]}"}
        res["status"] = "extracted_not_stored"
    return _finish(conn, settings, res, ean, a, store_url)


# ------------------------------------------------------------------------------------------------ summary
def facts_of_visit(conn: sqlite3.Connection, settings: Settings, ean: str, capture_id: int) -> tuple[list, list, list]:
    """(merged fact rows, page sections, images) for one visit: current versions only, OCR and Gemini findings merged per value."""
    from .push_store import latest_versions
    methods = settings.feature_store_methods
    skip = set(settings.feature_store_skip_attributes)
    latest = latest_versions(conn, methods)
    images = conn.execute("SELECT image_id, section FROM capture_images WHERE capture_id=? ORDER BY image_id",
                          (capture_id,)).fetchall()
    sec = {r["image_id"]: r["section"] for r in images}
    q = ",".join("?" * len(methods))
    merged: dict[tuple, dict] = {}
    pages: list[str] = []
    for o in conn.execute(
            f"SELECT image_id, capture_id, extraction_method, method_version, attribute, value_json, raw_text, "
            f"reference_level, ambiguity FROM observations WHERE isbn13=? AND extraction_method IN ({q}) "
            f"ORDER BY observation_id", (ean, *methods)):
        if o["attribute"] in skip or (ean, o["image_id"] or "", o["extraction_method"], o["method_version"]) not in latest:
            continue
        try:
            v = json.loads(o["value_json"]) if o["value_json"] is not None else None
        except ValueError:
            v = o["value_json"]
        if o["image_id"] is None:
            if o["capture_id"] == capture_id and o["attribute"] == "page_section_present":
                pages.append(str(v))
            elif o["capture_id"] == capture_id and o["attribute"] == "preview_listing":
                pages.append("preview: " + " ".join((o["raw_text"] or str(v)).split()))
            continue
        if o["image_id"] not in sec or v in (None, "", []):
            continue
        k = (o["image_id"], o["attribute"], json.dumps(v, ensure_ascii=False, sort_keys=True))
        m = merged.setdefault(k, {"image": o["image_id"], "section": sec[o["image_id"]], "attribute": o["attribute"],
                                  "value": v, "methods": [], "quote": "", "ref": None, "unclear": False})
        label = _METHOD_LABEL.get(o["extraction_method"], o["extraction_method"])
        if label not in m["methods"]:
            m["methods"].append(label)
        quote = " ".join((o["raw_text"] or "").split())
        if quote and (o["extraction_method"] == "gemini" or not m["quote"]):
            m["quote"] = quote
        if o["extraction_method"] == "gemini" and o["reference_level"]:
            m["ref"] = o["reference_level"]
        elif not m["ref"] and o["reference_level"]:
            m["ref"] = o["reference_level"]
        m["unclear"] = m["unclear"] or bool(o["ambiguity"])
    rows = sorted(merged.values(), key=lambda m: (m["image"], m["attribute"], str(m["value"])))
    for m in rows:
        m["methods"].sort(key=lambda x: ("OCR", "Gemini").index(x) if x in ("OCR", "Gemini") else 9)
    return rows, sorted(set(pages)), images


def _timing(visit_date: str | None, release: str | None) -> str:
    if not (visit_date and release):
        return "release date unknown - cannot tell if this visit was before or after release"
    d = (date.fromisoformat(visit_date) - date.fromisoformat(release)).days
    if d < 0:
        return f"visit {-d} day(s) BEFORE release - this is what the page showed before the book came out"
    if d == 0:
        return "visit on release day"
    return (f"visit {d} day(s) AFTER release - stickers like 'Bestseller' can be results of sales, "
            "not marketing; don't use them as pre-release features")


def _finish(conn: sqlite3.Connection, settings: Settings, res: dict, ean: str, asin: str | None,
            store_url: str | None) -> dict:
    res["finished_at"] = now()
    b = conn.execute("SELECT title, author, publisher, publication_date FROM books WHERE isbn13=?", (ean,)).fetchone()
    info = conn.execute("SELECT release_date FROM book_vlbtix_info WHERE isbn13=?", (ean,)).fetchone()
    release = _iso(info["release_date"]) if info and info["release_date"] else (b["publication_date"] if b else None)
    cap = conn.execute("SELECT capture_id, capture_date FROM captures WHERE isbn13=? ORDER BY captured_at DESC LIMIT 1",
                       (ean,)).fetchone()
    L = [f"run-book {ean}  ->  {res['status'].upper()}", ""]
    if b:
        L.append(f"Book      {b['title'] or '(no title)'} | {b['author'] or '?'} | {b['publisher'] or '?'}")
    L.append(f"IDs       ISBN {ean} | ASIN {asin or '(none - give --asin to link it)'}")
    if res.get("error"):
        L.append(f"Problem   {res['error']}")
    for n in res.get("notes", []):
        L.append(f"Note      {n}")
    rows, pages, images = ([], [], [])
    if cap:
        rows, pages, images = facts_of_visit(conn, settings, ean, cap["capture_id"])
        v = res.get("visit") or {}
        how = ("new visit" if v.get("done") else v.get("why", "earlier visit"))
        n_new = v.get("images_saved") or 0
        new_imgs = f": {n_new} new, {len(images) - n_new} already saved" if v.get("done") and images else ""
        L.append(f"Visit     {cap['capture_date']}: {how}; {len(images)} image(s){new_imgs}")
        L.append(f"Release   {release or '?'} - {_timing(cap['capture_date'], release)}")
    ext = res.get("extraction") or {}
    if ext.get("ocr"):
        o = ext["ocr"].get("main") or {}
        L.append(f"OCR       {o.get('completed', 0)} image(s) read now"
                 + (f", {o['failed']} failed" if o.get("failed") else "") + " (images read before are not read again)")
    if ext.get("gemini"):
        g = ext["gemini"]
        if g.get("mode") == "off":
            L.append("Gemini    off")
        else:
            L.append(f"Gemini    {g.get('mode')}: {g.get('sent', 0)} image(s) sent, {g.get('cached', 0)} answer(s) "
                     f"reused, ${g.get('cost_usd', 0)}" + (f" - {g['stopped']}" if g.get("stopped") else ""))
    p, mine = res.get("push") or {}, res.get("push_this_book")
    if p.get("error"):
        L.append(f"Stored    NO - {p['error']}")
        L.append("          the facts stay queued: start the store / fix the token, then push-observations")
    elif mine is not None:
        L.append(f"Stored    {store_url}: this book {mine['new']} new fact(s), {mine['duplicate'] + mine['already_in_store']}"
                 f" already there, {mine['rejected']} rejected")
        others = p.get("facts_accepted", 0) - mine["new"]
        if others > 0:
            L.append(f"          + {others} queued fact(s) of other books sent too")
        if p.get("rejected_file"):
            L.append(f"          rejected rows: {p['rejected_file']}")
        L.append(f"Look      {store_url}/v1/books/{asin or ean}/evidence   (or {store_url}/docs)")
    elif res["status"] == "extracted":
        L.append("Stored    not sent (--no-push); push-observations sends it later")
    if cap and res["status"] not in ("needs_login", "not_found", "stopped"):
        L += ["", "What the page showed on this visit"]
        by_img: dict[str, list] = {}
        for m in rows:
            by_img.setdefault(m["image"], []).append(m)
        for im in images:
            items = by_img.get(im["image_id"], [])
            L.append(f"  {im['image_id']}  {im['section'] or '?'}" + ("" if items else "   (nothing found)"))
            for m in items:
                val = ", ".join(map(str, m["value"])) if isinstance(m["value"], list) else str(m["value"])
                ref = _REF_LABEL.get(m["ref"] or "", m["ref"] or "")
                shown = ref and m["attribute"] in ("bestseller_claim", "social_platform_mention", "social_account",
                                                    "social_media_follower_count")
                tail = f"  ({ref})" if shown else ("  [unclear]" if m["unclear"] and m["ref"] in (None, "unknown")
                                                    else "")
                q = f"«{m['quote'][:70]}{'…' if len(m['quote']) > 70 else ''}»" if m["quote"] else ""
                L.append(f"     {m['attribute'] + ' = ' + val:<46} {' + '.join(m['methods']):<13} {q}{tail}")
        secs = [p_ for p_ in pages if not p_.startswith("preview: ")]
        if secs:
            L.append(f"  page     sections on the page: {', '.join(secs)}")
        for p_ in (p_ for p_ in pages if p_.startswith("preview: ")):
            L.append(f"  listed   {p_[9:]}")
    text = "\n".join(L)
    out = settings.path(settings.outputs_dir) / OUT_DIR
    out.mkdir(parents=True, exist_ok=True)
    path = out / f"run_book_{ean}_{res['finished_at'][:19].replace(':', '').replace('-', '')}.txt"
    path.write_text(text + "\n", encoding="utf-8")
    res["summary_file"] = str(path)
    res["summary_text"] = text + f"\n\n(saved: {path})"
    return res
