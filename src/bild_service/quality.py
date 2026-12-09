"""Data-quality audit, correction and feature validation for the image data set (v2).

    python -m bild_service quality-v2 [--input outputs/dataset_handover.xlsx] [--out outputs/quality_v2]

Reads ONLY the handover workbook (never modifies it), so it runs without the database, VLB-TIX access or any
LLM. Everything is deterministic: same input -> same output.

What it does
 1. Audit: completeness, duplicates, identifiers (EAN check digit, EAN->ASIN), referential integrity,
    taxonomy coverage, the six reported issues.
 2. Structure: stable observation IDs, normalised image types, entity scope (author/title/edition/publisher/
    campaign/event/account), claim type, canonical facts (deduplicated, every observation kept), event facts,
    series reconciliation with source precedence.
 3. Features v2: rebuilt from the observations with explicit states true / false / null (+ reason),
    n_channels split into distinct channels vs mentions, provenance of cover features, historical
    availability per feature and forecast horizon, leakage-safe model export.
 4. Outputs: dataset_quality_improved_v2.xlsx (original 6 tabs + QC tabs) and CSV/JSONL/MD reports.
"""
from __future__ import annotations

import csv
import hashlib
import json
import re
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta
from pathlib import Path

from .features import FEATURES, SELECTION, NOVI_CONTEXT, _evaluate, _text
from .isbn import is_valid_isbn13
from .util import write_csv, write_xlsx

VERSION = "quality-v2 (2026-11-20)"
HORIZONS = {"3m": 90, "1m": 30, "3w": 21, "2w": 14}            # NOVI feature cut-offs R-90/-30/-21/-14
BAND_WORDS = {"top", "good", "normal", "bad"}
COVER_TYPES = {"front_cover", "book_mockup_3d", "box_set_product_image", "product_mockup"}
IMAGE_TYPE_MAP = {  # deterministic normalisation of free image_type labels (original kept)
    "social_media_profile_screenshot": "social_media_graphic", "social_media_screenshot": "social_media_graphic",
    "marketing_promo_label": "promotional_label", "marketing_infographic": "marketing_graphic",
    "review_graphic": "marketing_graphic", "catalogue_page": "marketing_graphic", "event_listing": "event_poster",
    "promotional_video_still": "video_still", "video_thumbnail": "video_still", "product_demonstration_still": "video_still",
    "marketing_material_mockup": "marketing_graphic", "promotional_merchandise": "marketing_graphic",
    "product_mockup": "book_mockup_3d",
}
MARKETING_TYPES = re.compile(r"marketing|campaign|social|poster|promotional|catalogue|review_graphic|event")
CHANNELS = ["ch_social_ads", "ch_influencer", "ch_out_of_home", "ch_print_ads", "ch_radio_podcast",
            "ch_reader_platforms", "ch_book_fair", "ch_newsletter"]

# missing-value groups: which evidence base allows a reliable "false"
GROUP = {}
for _f in FEATURES:
    sub = _f.subcategory
    if _f.name.startswith(("cover_", "visual_")):
        GROUP[_f.name] = "cover"
    elif _f.rule and _f.rule[0] == "images":
        GROUP[_f.name] = "inventory"
    elif any(k in sub for k in ("Marketing Campaigns", "Trade Offers", "Author and Book Events")) or _f.name in (
            "priority_level", "campaign_size", "reading_copy"):
        GROUP[_f.name] = "marketing"
    else:
        GROUP[_f.name] = "any_image"
TEMPORAL = {}   # historical availability class (before horizon check)
for _f in FEATURES:
    rec = SELECTION.get(_f.name, ("", "", ""))
    if _f.name in ("bestseller_rank1", "bestseller_source", "award_status", "n_review_quotes", "review_source_type"):
        TEMPORAL[_f.name] = "known_post_cutoff"
    elif GROUP[_f.name] == "cover" or _f.name in ("has_author_photo", "is_translation", "is_box_set_or_collection",
                                                   "series_volume", "age_min", "printed_genre_label", "target_audience",
                                                   "has_digital_companion", "author_credential_shown"):
        TEMPORAL[_f.name] = "not_time_sensitive"
    else:
        TEMPORAL[_f.name] = "time_sensitive"
ENTITY = {  # entity scope of each feature
    "author": {"author_recognition", "prior_sales_claim", "max_social_followers", "author_social_presence",
               "author_credential_shown", "has_author_photo", "is_debut", "has_trend_reference"},
    "campaign": set(CHANNELS) | {"priority_level", "campaign_size", "n_channels", "seasonal_campaign", "has_pos_material",
                                 "has_media_appearance", "has_qr_or_digital_content", "has_trade_incentive",
                                 "has_merchandise", "has_cause_marketing", "reading_copy", "has_order_package",
                                 "n_marketing_images", "has_campaign_overview", "has_3d_mockup", "n_promotional_claims"},
    "event": {"has_author_events"},
    "edition": {"has_sprayed_edges", "is_special_edition", "has_premium_finish", "cover_is_provisional",
                "is_box_set_or_collection", "has_digital_companion", "has_binding_first_sale_date"},
    "publisher": {"has_quality_seal"},
}
AGG_REVIEW = {
    "series_volume": "max number on any image can belong to other volumes advertised -> use VLB-TIX volume first, image only with explicit 'Band N' for this title",
    "age_min": "an image can show other titles; keep smallest age only from cover/this title - review when several ages",
    "max_social_followers": "needs account, platform and measurement date; screenshots have no date",
    "prior_sales_claim": "figure can refer to author, series or another title - keep scope",
    "cover_palette": "most frequent bucket - should come from the front cover only",
    "n_channels": "DEPRECATED: counted distinct marketing texts, not channels -> n_distinct_marketing_channels / n_marketing_mentions",
    "bestseller_scope": "only author/previous-title level is pre-release; title level is leakage",
}
MONTHS = {m: i for i, m in enumerate(["januar", "februar", "märz", "april", "mai", "juni", "juli", "august", "september",
                                       "oktober", "november", "dezember"], 1)}
MONTHS.update({m: i for i, m in enumerate(["january", "february", "march", "april", "may", "june", "july", "august",
                                            "september", "october", "november", "december"], 1)})
MONTHS.update({"maerz": 3, "jan": 1, "feb": 2, "mär": 3, "apr": 4, "jun": 6, "jul": 7, "aug": 8, "sep": 9, "sept": 9,
               "okt": 10, "oct": 10, "nov": 11, "dez": 12, "dec": 12})


# ------------------------------------------------------------------------------------------------ helpers
def _read(path: Path) -> dict[str, tuple[list[str], list[dict]]]:
    import openpyxl
    wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
    out = {}
    try:
        for ws in wb.worksheets:
            it = ws.iter_rows(values_only=True)
            head = [str(h) if h is not None else "" for h in next(it, [])]
            rows = [{h: ("" if v is None else v) for h, v in zip(head, r)} for r in it if any(v not in (None, "") for v in r)]
            out[ws.title] = (head, rows)
    finally:
        wb.close()
    return out


def _s(v) -> str:
    return "" if v is None else str(v).strip()


def _norm(v: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[^\w€%#+./ -]", " ", _s(v).lower())).strip()


def _isbn10(ean: str) -> str | None:
    if not ean.startswith("978") or len(ean) != 13:
        return None
    body = ean[3:12]
    s = sum((10 - i) * int(c) for i, c in enumerate(body))
    chk = (11 - s % 11) % 11
    return body + ("X" if chk == 10 else str(chk))


def _parse_iso(t: str) -> date | None:
    try:
        return datetime.fromisoformat(_s(t)[:10]).date()
    except ValueError:
        return None


def parse_event_date(text: str) -> dict:
    """Day/month/year from free text WITHOUT inventing missing parts."""
    t = _s(text).lower()
    m = re.search(r"\b(\d{1,2})\.(\d{1,2})\.(\d{4}|\d{2})?\b", t)
    if m:
        d, mo, y = int(m.group(1)), int(m.group(2)), m.group(3)
        if 1 <= d <= 31 and 1 <= mo <= 12:
            y = (int(y) + 2000 if y and len(y) == 2 else int(y)) if y else None
            return {"day": d, "month": mo, "year": y, "precision": "day" if y else "day_month",
                    "iso": f"{y:04d}-{mo:02d}-{d:02d}" if y else None, "text": m.group(0)}
    m = re.search(r"\b(\d{4})-(\d{2})-(\d{2})\b", t)
    if m:
        return {"day": int(m.group(3)), "month": int(m.group(2)), "year": int(m.group(1)), "precision": "day",
                "iso": m.group(0), "text": m.group(0)}
    m = re.search(r"\b(\d{1,2})\.?\s+(" + "|".join(sorted(MONTHS, key=len, reverse=True)) + r")\.?\s*(\d{4})?", t)
    if m:
        d, mo, y = int(m.group(1)), MONTHS[m.group(2)], int(m.group(3)) if m.group(3) else None
        if 1 <= d <= 31:
            return {"day": d, "month": mo, "year": y, "precision": "day" if y else "day_month",
                    "iso": f"{y:04d}-{mo:02d}-{d:02d}" if y else None, "text": m.group(0)}
    m = re.search(r"\b(" + "|".join(sorted(MONTHS, key=len, reverse=True)) + r")\s*(\d{4})?\b", t)
    if m:
        y = int(m.group(2)) if m.group(2) else None
        return {"day": None, "month": MONTHS[m.group(1)], "year": y, "precision": "month_year" if y else "month",
                "iso": None, "text": m.group(0)}
    m = re.search(r"\b(20\d{2})\b", t)
    if m:
        return {"day": None, "month": None, "year": int(m.group(1)), "precision": "year", "iso": None, "text": m.group(0)}
    return {"day": None, "month": None, "year": None, "precision": "none", "iso": None, "text": ""}


def _event_type(t: str) -> str:
    for name, pat in (("signing", r"signier|signing"), ("reading_tour", r"lesereise|tour|tournee"),
                      ("book_fair", r"messe|fair|gamescom|spiel in essen"), ("premiere", r"premiere|launch|release event|release-party"),
                      ("reading", r"lesung|reading"), ("talk", r"gespräch|talk|podium|diskussion|conversation"),
                      ("press_event", r"press")):
        if re.search(pat, t):
            return name
    return "other"


# ------------------------------------------------------------------------------------------------ main
def quality_v2(input_path: Path, out_dir: Path) -> dict:
    if input_path.suffix.lower() != ".xlsx" or not input_path.is_file():
        raise FileNotFoundError(f"Eingabe-Arbeitsmappe nicht gefunden oder kein .xlsx: {input_path}")
    src_hash = hashlib.sha256(input_path.read_bytes()).hexdigest()
    sheets = _read(input_path)
    need = ["README", "Books", "Image findings", "Category map", "Features", "Book features (wide)"]
    missing = [s for s in need if s not in sheets]
    if missing:
        raise ValueError(f"der Arbeitsmappe fehlen Tabellenblätter: {missing}")
    out_dir.mkdir(parents=True, exist_ok=True)
    issues, log, review = [], [], []

    def issue(sev, sheet, col, n, eans, expl, fix, auto, status="open"):
        issues.append([f"Q{len(issues) + 1:03d}", sev, sheet, col, n, ", ".join(list(dict.fromkeys(eans))[:5]), expl, fix,
                       "yes" if auto else "no", status])

    def tlog(rule, desc, n, kind="deterministic"):
        log.append([f"T{len(log) + 1:02d}", rule, desc, n, kind])

    def rq(kind, ean, field, detail, action):
        review.append([f"R{len(review) + 1:04d}", kind, ean, field, detail, action, "pending"])

    bhead, books = sheets["Books"]
    fhead, finds = sheets["Image findings"]
    chead, cmap_rows = sheets["Category map"]
    _, feats_sheet = sheets["Features"]
    whead, wide_old = sheets["Book features (wide)"]
    title_col = next((h for h in bhead if h.startswith("Title")), "Title")
    band_col = next((h for h in bhead if "band" in h.lower()), None)

    # ---------------------------------------------------------------- A/B audit
    profile = {"input": str(input_path), "sha256": src_hash, "version": VERSION, "sheets": {}}
    for name, (head, rows) in sheets.items():
        miss = {h: sum(1 for r in rows if _s(r.get(h)) == "") for h in head}
        dup = len(rows) - len({json.dumps([_s(r.get(h)) for h in head]) for r in rows})
        eans = {_s(r.get("EAN")) for r in rows if r.get("EAN") not in (None, "")}
        profile["sheets"][name] = {"records": len(rows), "columns": head, "unique_eans": len(eans),
                                   "missing_by_column": {k: v for k, v in miss.items() if v}, "exact_duplicates": dup}
    book_ids = [_s(b["EAN"]) for b in books]
    book_set = set(book_ids)
    bad_ean = [e for e in book_ids if not is_valid_isbn13(e)]
    if bad_ean:
        issue("high", "Books", "EAN", len(bad_ean), bad_ean, "EAN fails ISBN-13 check digit", "fix source list", False)
    if len(book_ids) != len(book_set):
        issue("high", "Books", "EAN", len(book_ids) - len(book_set), [e for e, n in Counter(book_ids).items() if n > 1],
              "duplicate EAN rows in Books", "keep one row per EAN", False)
    asin_mis = [(e, _s(b["ASIN"])) for b in books for e in [_s(b["EAN"])]
                if _s(b["ASIN"]) and _isbn10(e) and _s(b["ASIN"]).upper() != _isbn10(e)]
    asin_missing = [_s(b["EAN"]) for b in books if not _s(b["ASIN"])]
    if asin_mis:
        issue("medium", "Books", "ASIN", len(asin_mis), [a[0] for a in asin_mis],
              "ASIN differs from the ISBN-10 derived from the EAN (other edition/marketplace ASIN?)",
              "confirm ASIN with NOVI watchlist before joining", False)
        for e, a in asin_mis:
            rq("asin_mismatch", e, "ASIN", f"ASIN {a} vs ISBN-10 {_isbn10(e)}", "confirm join key with NOVI")
    if asin_missing:
        issue("medium", "Books", "ASIN", len(asin_missing), asin_missing, "ASIN missing - cannot join with NOVI", "look up ASIN", False)
    no_title = [_s(b["EAN"]) for b in books if not _s(b.get(title_col))]
    if no_title:
        issue("low", "Books", title_col, len(no_title), no_title, "no title (weekly list has none, not readable on cover)",
              "take title from VLB-TIX metadata", False)
    orphan = [_s(f["EAN"]) for f in finds if _s(f["EAN"]) not in book_set]
    issue("high" if orphan else "info", "Image findings", "EAN", len(orphan), orphan,
          "findings whose EAN is not in Books" if orphan else "every finding maps to a book in Books",
          "add book or investigate" if orphan else "-", False, "open" if orphan else "passed")
    img_owner = defaultdict(set)
    for f in finds:
        img_owner[(_s(f["EAN"]), _s(f["Image"]))].add(_s(f["Image type"]))
    multi_type = [k for k, v in img_owner.items() if len(v) > 1]
    issue("medium" if multi_type else "info", "Image findings", "Image type", len(multi_type), [k[0] for k in multi_type],
          "same image has several image types" if multi_type else "each image has exactly one image type", "-", False,
          "open" if multi_type else "passed")
    cmap = {_s(r["Attribute"]): (_s(r["Category"]), _s(r["Subcategory"]), _s(r.get("Preferred name"))) for r in cmap_rows}
    unmapped = sorted({_s(f["Attribute"]) for f in finds} - set(cmap))
    issue("high" if unmapped else "info", "Category map", "Attribute", len(unmapped), [],
          f"attributes without category: {unmapped[:10]}" if unmapped else "all 236 attributes are in the category map",
          "add to taxonomy" if unmapped else "-", False, "open" if unmapped else "passed")
    feat_attr_missing = sorted({a for f in FEATURES for a in f.attrs if a not in cmap})
    if feat_attr_missing:
        issue("low", "Features", "Attributes used", len(feat_attr_missing), [],
              f"feature rules reference attributes not present in the data: {feat_attr_missing}",
              "keep (rules for future data) or remove", False)
    ex_dup = Counter((_s(f["EAN"]), _s(f["Image"]), _s(f["Attribute"]), _s(f["Value"]), _s(f["Evidence"])) for f in finds)
    n_dup = sum(n - 1 for n in ex_dup.values() if n > 1)
    issue("low" if n_dup else "info", "Image findings", "all", n_dup, [k[0] for k, n in ex_dup.items() if n > 1],
          "identical finding repeated on the same image" if n_dup else "no identical duplicate findings",
          "keep all rows; canonical facts count them once" if n_dup else "-", True, "handled" if n_dup else "passed")
    ev_types = Counter(_s(f["Evidence type"]) for f in finds)
    bad_ev = {k: v for k, v in ev_types.items() if k not in ("visible_text", "visual_observation", "interpretation")}
    if bad_ev:
        issue("medium", "Image findings", "Evidence type", sum(bad_ev.values()), [], f"unexpected evidence types {bad_ev}", "map", False)
    empty_val = [_s(f["EAN"]) for f in finds if _s(f["Value"]) == ""]
    if empty_val:
        issue("low", "Image findings", "Value", len(empty_val), empty_val, "finding without value", "keep; excluded from rules", True, "handled")
    types = Counter(_s(f["Image type"]) for f in finds)
    nonstd = {k: v for k, v in types.items() if k in IMAGE_TYPE_MAP}
    if nonstd:
        issue("low", "Image findings", "Image type", sum(nonstd.values()), [], f"{len(nonstd)} non-standard image-type labels: {sorted(nonstd)}",
              "normalised in 'Image type (normalised)', original kept", True, "corrected")
    if "Image needs review" in fhead:
        nr = {(_s(f["EAN"]), _s(f["Image"])) for f in finds if _s(f["Image needs review"]) == "yes"}
        issue("medium", "Image findings", "Image needs review", len(nr), [k[0] for k in nr],
              "images flagged needs_review by the extractor (unreadable text, mockup vs final cover, unnamed people ...)",
              "listed in review queue", False)
        for k in sorted(nr):
            rr = next((_s(f["Image review reason"]) for f in finds if (_s(f["EAN"]), _s(f["Image"])) == k), "")
            rq("image_needs_review", k[0], k[1], rr[:200], "check image / extraction")
    if band_col:
        issue("info", "Books", band_col, len(books), [], "sales band present (sampling label only)",
              "never exported into model tables (tested)", True, "handled")

    # ---------------------------------------------------------------- C. structured observations
    obs = []
    img_types = defaultdict(dict)
    for i, f in enumerate(finds, start=2):
        it = _s(f["Image type"])
        itn = IMAGE_TYPE_MAP.get(it, it or "unknown")
        attr = _s(f["Attribute"])
        val = _s(f["Value"])
        ev_type = _s(f["Evidence type"])
        txt = f"{val} {_s(f['Evidence'])}".lower()
        if attr.startswith(("author_", "social_media_")) or attr in ("prior_title_sales_claim", "sales_figure_claim"):
            scope = "author" if attr.startswith("author") or "author" in txt or "autor" in txt else "title_or_author"
        elif attr.startswith(("publisher_", "brand_")) or attr in ("franchise_label",):
            scope = "publisher"
        elif attr.startswith(("marketing_", "promotional_campaign", "preorder", "packaging", "trade_", "order_",
                              "podcast", "media_", "print_media", "seasonal")):
            scope = "campaign"
        elif attr.startswith("event_") or attr == "author_event":
            scope = "event"
        elif attr.startswith(("edition_", "price", "isbn_", "book_format", "product_format")):
            scope = "edition"
        elif attr.startswith("bestseller") or attr.startswith("review_"):
            scope = ("author" if re.search(r"autor|author", txt) else "other_title" if re.search(r"previous|vorherig|über ", txt)
                     else "series" if re.search(r"serie|reihe|series", txt) else "title")
        else:
            scope = "title"
        claim_attrs = ("bestseller", "award", "review", "promotional_claim", "sales", "prior_title", "author_recognition",
                       "debut", "marketing_slogan", "translation_claim", "foreign_rights", "advertised", "media_presence")
        if ev_type == "interpretation":
            claim = "ai_interpretation"
        elif ev_type == "visual_observation":
            claim = "visual_observation"
        elif any(attr.startswith(c) for c in claim_attrs):
            claim = "promotional_claim"
        else:
            claim = "explicit_statement"
        o = {"obs_id": f"F{i:05d}", "row": i, "ean": _s(f["EAN"]), "image_id": _s(f["Image"]), "image_type": it,
             "image_type_norm": itn, "attribute": attr, "preferred": _s(f.get("Preferred name")) or attr,
             "category": _s(f["Category"]), "subcategory": _s(f["Subcategory"]), "value": val, "evidence": _s(f["Evidence"]),
             "evidence_type": ev_type, "entity_scope": scope, "claim_type": claim,
             "captured_at": _s(f["Image captured at"]), "extracted_at": _s(f["Extracted at"])}
        obs.append(o)
        img_types[o["ean"]][o["image_id"]] = (itn, o["captured_at"], o["extracted_at"])
    tlog("image_type_normalisation", "free image_type labels mapped to standard set (original kept)", sum(nonstd.values()))
    tlog("observation_ids", "stable obs_id = F + worksheet row; entity scope and claim type assigned by attribute/evidence rules", len(obs))

    # canonical facts
    canon = {}
    for o in obs:
        key = (o["ean"], o["preferred"], _norm(o["value"]))
        cid = "C" + hashlib.sha1("|".join(key).encode()).hexdigest()[:10]
        c = canon.setdefault(cid, {"canonical_fact_id": cid, "ean": o["ean"], "attribute": o["preferred"],
                                   "value": o["value"], "entity_scope": o["entity_scope"], "claim_type": o["claim_type"],
                                   "category": o["category"], "subcategory": o["subcategory"], "observations": [], "images": []})
        c["observations"].append(o["obs_id"])
        if o["image_id"] not in c["images"]:
            c["images"].append(o["image_id"])
        o["canonical_fact_id"] = cid
    multi = sum(1 for c in canon.values() if len(c["observations"]) > 1)
    tlog("canonical_facts", f"same book + preferred attribute + normalised value -> one fact; {multi} facts supported by >1 observation",
         len(canon))

    # ---------------------------------------------------------------- events (Issue 2)
    ev_attrs = {"author_event", "event_name", "event_date", "event_time", "event_venue", "event_location", "event_address",
                "event_month", "event_year", "event_language", "event_guest_country", "event_moderator", "event_moderator_role",
                "event_duration"}
    by_img = defaultdict(list)
    for o in obs:
        if o["attribute"] in ev_attrs:
            by_img[(o["ean"], o["image_id"])].append(o)
    events, ev_keys = [], {}
    for (ean, img), lst in sorted(by_img.items()):
        txt = " | ".join(f"{o['value']} {o['evidence']}" for o in lst)
        names = [o["value"] for o in lst if o["attribute"] in ("author_event", "event_name")]
        dates = [parse_event_date(o["value"] + " " + o["evidence"]) for o in lst
                 if o["attribute"] in ("event_date", "event_time", "event_month", "event_year")] or [parse_event_date(txt)]
        dates = [d for d in dates if d["precision"] != "none"] or [parse_event_date("")]
        loc = next((o["value"] for o in lst if o["attribute"] in ("event_location", "event_venue", "event_address")), "")
        status = ("planned" if re.search(r"geplant|planned|in planung|in vorbereitung|being planned|planung", txt.lower())
                  else "advertised" if dates[0]["precision"] != "none" else "mentioned")
        distinct_dates = {(d["day"], d["month"], d["year"]) for d in dates}
        for d in dates:
            etype = _event_type(" ".join(names).lower() or txt.lower())
            key = (ean, etype, d["day"], d["month"], d["year"], _norm(loc)) if d["precision"] != "none" or loc else (ean, etype, img)
            eid = ev_keys.get(key)
            if eid:
                ev = next(e for e in events if e["event_id"] == eid)
                ev["source_image_ids"] += f",{img}" if img not in ev["source_image_ids"].split(",") else ""
                ev["n_observations"] += len(lst)
                continue
            eid = f"E{len(events) + 1:04d}"
            ev_keys[key] = eid
            needs = d["precision"] not in ("day",) or len(distinct_dates) > 1 or not loc
            events.append({"event_id": eid, "isbn": ean, "event_type": etype, "event_name": "; ".join(dict.fromkeys(names))[:200],
                           "event_date": d["iso"] or "", "original_date_text": d["text"], "date_precision": d["precision"],
                           "day": d["day"] or "", "month": d["month"] or "", "year": d["year"] or "",
                           "event_location": loc, "event_status": status, "related_author": "",
                           "source_image_ids": img, "source_evidence": txt[:300], "first_observed_at": lst[0]["captured_at"],
                           "source_published_at": "", "n_observations": len(lst), "needs_review": "yes" if needs else "no"})
            if needs:
                rq("event_incomplete", ean, eid, f"{etype}; date '{d['text'] or '-'}' ({d['precision']}); location '{loc or '-'}'",
                   "complete date/location only from evidence; do not invent the year")
    ev_books = {e["isbn"] for e in events}
    issue("high", "Book features (wide)", "has_author_events", sum(1 for w in wide_old if _s(w.get("has_author_events")) == "yes"),
          [], f"author events flagged for many books but few dated: only {sum(1 for e in events if e['date_precision'] == 'day')} "
              f"events have a full date; {sum(1 for e in events if e['date_precision'] in ('day_month', 'month', 'month_year'))} partial",
          "structured Event Facts table (date precision kept, year never invented)", True, "corrected")
    tlog("event_facts", "event records per image, deduplicated by book+type+date+location; partial dates kept partial", len(events))

    # ---------------------------------------------------------------- series (Issue 3)
    series_rows = []
    img_series = defaultdict(list)
    for o in obs:
        if o["attribute"] in ("series_label", "series_or_cycle_label", "collection_volume_number", "volume_numbers"):
            img_series[o["ean"]].append(o)
    n_conf = 0
    for b in books:
        ean = _s(b["EAN"])
        s_name, s_vol = _s(b.get("Series (VLB-TIX)")), _s(b.get("Volume"))
        lst = img_series.get(ean, [])
        img_name = next((o["value"] for o in lst if o["attribute"] in ("series_label", "series_or_cycle_label")), "")
        vols = sorted({int(x) for o in lst for x in re.findall(r"(?:band|vol\.?|teil|book|#)\s*(\d{1,3})", (o["value"] + " " + o["evidence"]).lower())}
                      | {int(o["value"]) for o in lst if o["attribute"] == "collection_volume_number" and re.fullmatch(r"\d{1,3}", o["value"])})
        if not (s_name or s_vol or lst):
            continue
        final_vol, src, conflict = "", "", ""
        if s_vol:
            final_vol, src = s_vol, "vlbtix_metadata"
            if vols and str(vols[0]) != s_vol and int(s_vol) not in vols:
                conflict = f"image volumes {vols} vs VLB-TIX {s_vol}"
        elif len(vols) == 1:
            final_vol, src = str(vols[0]), "image_explicit_volume"
        elif len(vols) > 1:
            src, conflict = "unresolved", f"several volumes on images {vols} (other titles advertised?)"
        if conflict:
            n_conf += 1
            rq("series_conflict", ean, "series_volume", conflict, "VLB-TIX metadata wins unless reviewer decides otherwise")
        series_rows.append([ean, s_name, s_vol, img_name, ",".join(map(str, vols)), final_vol, src, conflict,
                            ",".join(sorted({o["image_id"] for o in lst}))])
    n_struct = sum(1 for r in series_rows if r[2])
    n_img = sum(1 for r in series_rows if r[4])
    issue("medium", "Book features (wide)", "series_volume", n_struct, [r[0] for r in series_rows if r[2] and not r[4]],
          f"{n_struct} books have a VLB-TIX volume, only {n_img} have a volume on images (image text often shows no 'Band N'); "
          f"{n_conf} conflicts", "source precedence: VLB-TIX metadata > explicit image volume; conflicts to review", True, "corrected")
    tlog("series_precedence", "series_volume = VLB-TIX volume, else single explicit image volume; conflicts flagged", len(series_rows))

    # ---------------------------------------------------------------- features v2
    per_book = defaultdict(list)
    for o in obs:
        per_book[o["ean"]].append({"attribute": o["attribute"], "value": o["value"], "evidence": o["evidence"],
                                   "image_type": o["image_type"], "image_id": o["image_id"],
                                   "downloaded_at": o["captured_at"], "extracted_at": o["extracted_at"]})
    pub = {_s(b["EAN"]): _parse_iso(_s(b.get("Publication date"))) for b in books}
    asin = {_s(b["EAN"]): _s(b.get("ASIN")) for b in books}
    series_final = {r[0]: r for r in series_rows}
    old = {_s(w["EAN"]): w for w in wide_old}
    states, wide_new, changes = [], [], Counter()
    cover_flags, conflicts = defaultdict(list), defaultdict(list)
    metrics = defaultdict(lambda: Counter())
    support_imgs = defaultdict(set)
    feat_names = [f.name for f in FEATURES if f.name != "n_channels"] + ["n_distinct_marketing_channels", "n_marketing_mentions"]
    for ean in book_ids:
        fl = per_book.get(ean, [])
        imgs = [{"image_id": k, "image_type": v[0], "downloaded_at": v[1], "extracted_at": v[2]} for k, v in img_types[ean].items()]
        has_marketing = any(MARKETING_TYPES.search(i["image_type"]) for i in imgs) or any(
            o["attribute"].startswith(("marketing_", "promotional_campaign")) for o in fl)
        has_cover = any(i["image_type"] in COVER_TYPES for i in imgs)
        captured = min((i["downloaded_at"] for i in imgs if i["downloaded_at"]), default="")
        row = {"EAN": ean}
        for feat in FEATURES:
            value, ev = _evaluate(feat, fl, imgs)
            group = GROUP[feat.name]
            ev_imgs = sorted({e["image_id"] for e in ev}) if ev else []
            ev_types = sorted({IMAGE_TYPE_MAP.get(e["image_type"], e["image_type"]) for e in ev}) if ev else []
            positive = (value is True) or (feat.ftype == "ordinal" and value not in (None, feat.levels[0])) or (
                feat.ftype in ("number", "count", "category") and value not in (None, 0, ""))
            reason, provenance = "", ""
            if feat.name == "series_volume":
                sr = series_final.get(ean)
                value = int(sr[5]) if sr and sr[5].isdigit() else None
                positive = value is not None
                provenance = sr[6] if sr else ""
                reason = "" if positive else "no verified volume"
            if positive:
                state = "value" if feat.ftype in ("number", "count", "category", "ordinal") else "true"
                if group == "cover":
                    provenance = "cover_image" if set(ev_types) <= COVER_TYPES | {"front_cover"} else "non_cover_image"
                    if provenance == "non_cover_image":
                        cover_flags[ean].append(f"{feat.name}={value} from {'/'.join(ev_types)} {','.join(ev_imgs)}")
            else:
                if feat.ftype == "count" and group == "inventory":
                    state, value = "value", value or 0
                elif group == "marketing":
                    state, reason = ("false", "no evidence in supplied marketing material") if has_marketing else (
                        "null", "no marketing material supplied")
                elif group == "cover":
                    state, reason = "null", "no cover information" if has_cover else "no cover image"
                elif feat.ftype in ("number", "category"):
                    state, reason = "null", "not stated on any image"
                elif feat.ftype == "count":
                    state, value, reason = "value", 0, "counted over analysed images"
                else:
                    state, reason = "false", f"not found in {len(imgs)} analysed image(s) (weak negative)"
                if state in ("null",):
                    value = None
                elif state == "false" and feat.ftype == "ordinal":
                    value = feat.levels[0]
                elif state == "false":
                    value = False
            if feat.name == "n_channels":
                continue
            tclass = TEMPORAL[feat.name]
            hist = {}
            for h, days in HORIZONS.items():
                if tclass == "not_time_sensitive":
                    hist[h] = "not_time_sensitive"
                elif tclass == "known_post_cutoff":
                    hist[h] = "known_post_cutoff"
                elif pub.get(ean) and captured and _parse_iso(captured) and _parse_iso(captured) <= pub[ean] - timedelta(days=days):
                    hist[h] = "historically_verified"
                else:
                    hist[h] = "historically_unverified"
            states.append([ean, feat.name, state, "" if value is None else value, reason, provenance, ",".join(ev_imgs),
                           ",".join(ev_types), captured, tclass, *[hist[h] for h in HORIZONS]])
            row[feat.name] = (state, value)
            m = metrics[feat.name]
            m[state] += 1
            if ev_imgs and state in ("true", "value"):
                support_imgs[feat.name].update((ean, x) for x in ev_imgs)
            if group == "cover" and provenance == "non_cover_image":
                m["uncertain"] += 1
            if feat.ftype == "category":
                pool = [e for e in fl if e["attribute"] in feat.attrs and (group != "cover" or
                        IMAGE_TYPE_MAP.get(e["image_type"], e["image_type"]) in COVER_TYPES | {"front_cover"})]
                buckets = {_evaluate(feat, [e], imgs)[0] for e in pool} - {None, "other"}
                if len(buckets) > 1:
                    m["conflict"] += 1
                    conflicts[ean].append(f"{feat.name}: {sorted(buckets)}")
            for h in HORIZONS:
                if hist[h] in ("historically_verified", "not_time_sensitive") and state in ("true", "false", "value"):
                    m[f"usable_{h}"] += 1
            ov = _s(old.get(ean, {}).get(feat.name))
            nv = "yes" if value is True else "no" if value is False else ("" if value is None else str(value))
            if ov != nv:
                changes[(feat.name, f"{ov or '∅'} -> {nv or 'null'}")] += 1
        # n_channels split (Issue 1)
        flags = [row[c] for c in CHANNELS]
        distinct = sum(1 for s, v in flags if v is True)
        dist_val = distinct if has_marketing or distinct else None
        mentions = len({_norm(o["value"]) for o in fl if o["attribute"] in ("marketing_activity", "marketing_platform", "print_media_placement")})
        for nm, v, why in (("n_distinct_marketing_channels", dist_val, "" if dist_val is not None else "no marketing material supplied"),
                           ("n_marketing_mentions", mentions if has_marketing or mentions else None, "")):
            st = "value" if v is not None else "null"
            states.append([ean, nm, st, "" if v is None else v, why, "", "", "", captured, "time_sensitive",
                           *["historically_unverified"] * len(HORIZONS)])
            row[nm] = (st, v)
            metrics[nm][st] += 1
        wide_new.append(row)
    for ean, fl_ in cover_flags.items():
        rq("cover_provenance", ean, "cover/visual features", "; ".join(fl_)[:300], "confirm the values describe this book's cover")
    for ean, cf in conflicts.items():
        rq("conflicting_values", ean, "category features", "; ".join(cf)[:300], "decide which image/value describes the book")
    n_ch_diff = sum(1 for w in wide_old if _s(w.get("n_channels")) not in ("", "None") and
                    int(float(w["n_channels"])) != sum(1 for c in CHANNELS if _s(w.get(c)) == "yes"))
    over8 = sum(1 for w in wide_old if _s(w.get("n_channels")) not in ("", "None") and float(w["n_channels"]) > 8)
    issue("high", "Book features (wide)", "n_channels", n_ch_diff, [_s(w["EAN"]) for w in wide_old if _s(w.get("n_channels")) not in ("", "None")
          and int(float(w["n_channels"])) != sum(1 for c in CHANNELS if _s(w.get(c)) == "yes")],
          f"n_channels counted distinct marketing texts (activities/platforms/placements), not channels; {over8} books > 8",
          "split into n_distinct_marketing_channels (sum of 8 flags) and n_marketing_mentions (distinct texts)", True, "corrected")
    tlog("n_channels_split", "n_channels deprecated -> n_distinct_marketing_channels + n_marketing_mentions", n_ch_diff)
    no_front = [e for e in book_ids if not any(v[0] == "front_cover" for v in img_types[e].values())]
    nc = metrics["cover_palette"]["uncertain"]
    issue("medium", "Book features (wide)", "cover_*/visual_*", len(no_front), no_front,
          f"{len(no_front)} books have no image typed front_cover; cover features then come from mockups/banners "
          f"(cover_palette from non-cover images: {nc} books)",
          "provenance column (cover_image / non_cover_image) + review queue; values kept", True, "corrected")
    n_false = sum(1 for s in states if s[2] == "false")
    n_null = sum(1 for s in states if s[2] == "null")
    issue("high", "Book features (wide)", "flags", n_null, [], f"'no' mixed absent and unknown: now {n_false} false (with reason) and "
          f"{n_null} null (no material / not stated)", "explicit states true/false/null + reason per book and feature", True, "corrected")
    tlog("missingness_states", "yes/no replaced by true/false/null with reason (marketing features null when no marketing material; "
         "cover features null without cover; numbers/categories null when not stated)", n_null)
    after = sum(1 for e in book_ids if pub.get(e) and img_types[e] and min(_parse_iso(v[1]) or date.max for v in img_types[e].values()) > pub[e])
    issue("critical", "Books", "Publication date", after, [e for e in book_ids if pub.get(e) and img_types[e]
          and min(_parse_iso(v[1]) or date.max for v in img_types[e].values()) > pub[e]],
          f"{after} of {len(book_ids)} books were captured after publication - capture date proves nothing about pre-release availability",
          "historical availability per feature and horizon; leakage-safe export keeps only verified / not time-sensitive features", True, "corrected")
    tlog("historical_availability", "per feature x horizon: historically_verified only if captured <= release - horizon; "
         "known_post_cutoff for leakage features; cover/book metadata not_time_sensitive", len(states))

    # ---------------------------------------------------------------- dictionary v2, NOVI mapping, metrics
    def entity_of(n):
        return next((k for k, v in ENTITY.items() if n in v), "title")
    defs = {f.name: f for f in FEATURES}
    dict_rows, novi_rows, metric_rows = [], [], []
    n_books = len(book_ids)
    for n in feat_names:
        f = defs.get(n)
        if n == "n_distinct_marketing_channels":
            cat, sub, desc, dtype, valid, attrs, agg = ("Marketing Campaigns, Materials and Engagement", "Campaign Activities and Channels",
                                                       "Number of the 8 marketing channel flags that are true", "integer", "0-8",
                                                       ", ".join(CHANNELS), "sum of channel flags")
            rec = ("core", "new", "replaces n_channels")
        elif n == "n_marketing_mentions":
            cat, sub, desc, dtype, valid, attrs, agg = ("Marketing Campaigns, Materials and Engagement", "Campaign Activities and Channels",
                                                       "Number of distinct marketing activity/platform/placement texts (old n_channels)",
                                                       "integer", ">=0", "marketing_activity, marketing_platform, print_media_placement",
                                                       "distinct normalised texts")
            rec = ("test", "new", "old n_channels definition, renamed")
        else:
            cat, _, sub = f.subcategory.partition(" > ")
            dtype = {"flag": "boolean", "ordinal": "ordinal", "category": "categorical", "number": "numeric", "count": "integer"}[f.ftype]
            valid = " / ".join(map(str, f.levels)) if f.levels else (">=0" if f.ftype in ("number", "count") else "")
            desc, attrs, agg = f.description, ", ".join(f.attrs) or "(image types)", f.aggregation
            rec = SELECTION.get(n, ("test", "?", ""))
        group = GROUP.get(n, "marketing")
        miss_rule = {"marketing": "true = evidence; false = marketing material supplied but no evidence; null = no marketing material",
                     "cover": "value = from cover/mockup image; null = no cover information; non-cover source flagged",
                     "inventory": "always counted (0 allowed)",
                     "any_image": "true/value = evidence; false = not found on analysed images (weak negative); null for numbers/categories not stated"}[group]
        tclass = TEMPORAL.get(n, "time_sensitive")
        m = metrics[n]
        pos, neg, unk = m["true"] + m["value"], m["false"], m["null"]
        if n in ("n_distinct_marketing_channels", "n_marketing_mentions"):
            pos = sum(1 for r in wide_new if r[n][1]) ; neg = sum(1 for r in wide_new if r[n][1] == 0); unk = m["null"]
        usable = round(100 * (n_books - unk) / n_books, 1)
        n_review = sum(1 for r in review if r[3] == n)
        examples = list(dict.fromkeys(str(r[n][1]) for r in wide_new if r[n][1] not in (None, False, 0, "", "none")))[:3]
        status = "needs_review" if n in AGG_REVIEW or n_review else "proposed"
        if tclass == "known_post_cutoff":
            final_rec = "exclude"
        elif rec[0] in ("core", "test") and usable and pos / n_books < 0.02:
            final_rec = "defer"
        else:
            final_rec = rec[0]
        dict_rows.append([f"F{len(dict_rows) + 1:03d}", n, cat, sub, desc, dtype, valid, attrs,
                          "VLB-TIX metadata > explicit image volume" if n == "series_volume" else "image findings",
                          agg, AGG_REVIEW.get(n, ""), miss_rule, tclass, entity_of(n),
                          "promotional claims are not verified facts" if entity_of(n) in ("author", "title") else "printed text or visual evidence",
                          "state counts, conflicts, provenance", rec[1], final_rec, rec[2], status, " | ".join(examples)])
        novi_rows.append([n, rec[1] if rec[1] not in ("new", "-", "?") else "-", "yes" if rec[1] == "new" else "partly" if "partly" in rec[1] else "no",
                          f"{usable} % usable; {m['conflict']} conflicts; {m['uncertain']} uncertain provenance",
                          tclass, final_rec])
        metric_rows.append([n, pos, neg, unk, m["conflict"], m["uncertain"], len(support_imgs[n]), usable,
                            round(100 * n_review / n_books, 1), *[m[f"usable_{h}"] for h in HORIZONS]])
    tlog("feature_dictionary_v2", "64 features reviewed (+2 replacing n_channels); recommendation 'defer' when <2 % positive; "
         "known_post_cutoff -> exclude", len(dict_rows))

    # ---------------------------------------------------------------- leakage-safe model export
    rec_of = {r[1]: r[17] for r in dict_rows}
    model_feats = [n for n in feat_names if rec_of.get(n) in ("core", "test")]
    st_idx = {(s[0], s[1]): s for s in states}
    model_rows = []
    for ean in book_ids:
        for h, days in HORIZONS.items():
            cutoff = (pub[ean] - timedelta(days=days)).isoformat() if pub.get(ean) else ""
            vals, avail = [], 0
            for n in model_feats:
                s = st_idx[(ean, n)]
                ok = s[10 + list(HORIZONS).index(h)] in ("historically_verified", "not_time_sensitive") and s[2] in ("true", "false", "value")
                v = s[3] if ok else ""
                v = 1 if v is True else 0 if v is False else v
                vals.append(v)
                avail += ok
            model_rows.append([ean, asin.get(ean, ""), h, cutoff, VERSION, avail, len(model_feats), *vals])
    model_head = ["EAN", "ASIN", "Horizon", "Forecast cutoff date", "Taxonomy/feature version", "Features available",
                  "Features total", *model_feats]
    assert not any(w in BAND_WORDS for w in (h.lower() for h in model_head)), "sampling label leaked into model table"

    # ---------------------------------------------------------------- manual review sample
    sample, seen = [], set()
    def add(ean, why):
        if ean and (ean, why) not in seen and len([s for s in sample if s[1] == why]) < 6:
            seen.add((ean, why)); sample.append([ean, why])
    for ean in book_ids:
        n_m = sum(1 for v in img_types[ean].values() if MARKETING_TYPES.search(v[0]))
        if n_m >= 2: add(ean, "multiple marketing images")
        if ean in ev_books: add(ean, "event information")
        if any(e["isbn"] == ean and e["date_precision"] not in ("day",) for e in events): add(ean, "incomplete event date")
        if ean in no_front: add(ean, "no identifiable front cover")
        if any(r[2] == ean and r[1] == "series_conflict" for r in review): add(ean, "series conflict")
        if st_idx[(ean, "is_special_edition")][2] == "true": add(ean, "special edition")
        if any(r[2] == ean and r[1] == "cover_provenance" for r in review): add(ean, "cover feature from non-cover image")
        if len(img_types[ean]) == 1: add(ean, "sparse image coverage (1 image)")

    # ---------------------------------------------------------------- outputs
    issue_head = ["Issue ID", "Severity", "Sheet", "Column", "Affected records", "Example EANs", "Explanation",
                  "Proposed correction", "Automatic correction safe", "Review status"]
    sev_order = {"critical": 0, "high": 1, "medium": 2, "low": 3, "info": 4}
    issues.sort(key=lambda r: (sev_order.get(r[1], 9), r[0]))
    dict_head = ["Feature ID", "Feature", "Category", "Subcategory", "Business definition", "Data type", "Valid values",
                 "Source attributes", "Source precedence", "Aggregation rule", "Aggregation review note", "Missing-value rule",
                 "Temporal relevance", "Entity scope", "Evidence requirement", "Quality checks", "NOVI equivalent",
                 "Recommendation v2", "Rationale", "Review status", "Example values"]
    novi_head = ["VLB-TIX feature", "Existing NOVI equivalent", "Incremental information", "Data quality",
                 "Historical availability", "Recommendation"]
    metric_head = ["Feature", "Books positive", "Books confirmed negative", "Books unknown", "Books conflicting",
                   "Books uncertain provenance", "Supporting images", "% usable", "% needing review",
                   *[f"Usable at cut-off {h}" for h in HORIZONS]]
    state_head = ["EAN", "Feature", "State", "Value", "Reason", "Provenance", "Evidence images", "Evidence image types",
                  "First captured", "Temporal class", *[f"Historical availability {h}" for h in HORIZONS]]
    event_head = list(events[0].keys()) if events else ["event_id"]
    review_head = ["Review ID", "Type", "EAN", "Field", "Detail", "Suggested action", "Status"]
    log_head = ["Rule ID", "Rule", "Description", "Records affected", "Kind"]
    series_head = ["EAN", "Series (VLB-TIX)", "Volume (VLB-TIX)", "Series on image", "Volumes on image", "Final volume",
                   "Source", "Conflict", "Image IDs"]
    change_rows = [[k[0], k[1], v] for k, v in sorted(changes.items(), key=lambda kv: (kv[0][0], -kv[1]))]
    obs_head = ["obs_id", "EAN", "Image", "Image type", "Image type (normalised)", "Attribute", "Preferred name",
                "Value", "Evidence", "Evidence type", "Entity scope", "Claim type", "Canonical fact ID"]
    obs_rows = [[o["obs_id"], o["ean"], o["image_id"], o["image_type"], o["image_type_norm"], o["attribute"], o["preferred"],
                 o["value"], o["evidence"], o["evidence_type"], o["entity_scope"], o["claim_type"], o["canonical_fact_id"]] for o in obs]
    wide_head2 = ["EAN", *feat_names]
    wide_rows2 = [[r["EAN"], *[("TRUE" if r[n][1] is True else "FALSE" if r[n][1] is False else r[n][1]) for n in feat_names]] for r in wide_new]
    decisions = [
        ["Model interface", "Which NOVI versions/horizons get image features first (3m where own rank is weak, or all)?", "all core/test", "no test can be specified"],
        ["Model interface", "Index by EAN, ASIN or ASIN + forecast date? (export uses EAN+ASIN+horizon+cut-off)", "all", "join with NOVI watchlist undefined"],
        ["Model interface", "Retraining with new columns or separate enrichment layer?", "all", "schema change needs approval"],
        ["Missing data", "Is 'not found on supplied marketing material' an acceptable negative (false) or must it stay null?", "marketing features", "model sees fewer negatives / more NaN"],
        ["Missing data", "Is absence of a claim on all analysed images a valid 'false' (weak negative)?", "claim features", "same"],
        ["Historical availability", "Is the publisher preview (Vorschau) date acceptable proof that the trade material existed before the cut-off?", "all time-sensitive", f"without it only {sum(1 for e in book_ids if any(s for s in states if s[0] == e and s[10] == 'historically_verified'))} books are historically verified"],
        ["Historical availability", "Use unverified features in LIVE predictions while excluding them from retrospective training?", "all time-sensitive", "no historical training possible"],
        ["Events", "Keep dated events as raw records or aggregate into forecast windows (e.g. events before cut-off)?", "has_author_events", "event feature not time-safe"],
        ["Channels", "Are the 8 channel flags the agreed definition of a distinct channel (social ads, influencer, OOH, print, radio/podcast, reader platforms, book fair, newsletter)?", "n_distinct_marketing_channels", "channel count not final"],
        ["Campaigns", "How to count overlapping campaigns across images (canonical facts count each text once)?", "campaign features", "possible double counting"],
        ["Source precedence", "Confirm VLB-TIX metadata wins over image text for series/volume.", "series_volume", f"{n_conf} conflicts stay open"],
        ["Source precedence", "Which AI-interpreted features (visual_genre, visual_mood, cover_*) are reliable enough to test?", "cover/visual features", "risk of noisy features"],
        ["Model performance", "Baseline (CORE82), cohort (later releases, time split) and metric (+-1 class hit rate, rank correlation) for the test?", "all", "no acceptance criterion"],
        ["Model performance", "Minimum improvement before a feature is approved?", "all", "features cannot be approved"],
    ]
    readme_rows = [
        ["Version", VERSION], ["Input", f"{input_path.name} (sha256 {src_hash[:16]}...) - not modified"],
        ["Original tabs", "README, Books, Image findings, Category map, Features, Book features (wide) - unchanged copies"],
        ["New tabs", "Data Quality Report, Review Queue, Observations, Event Facts, Series Reconciliation, Feature States, "
                     "Book features v2, Feature Dictionary v2, Feature Quality, NOVI Mapping, Model export (leakage-safe), "
                     "Manual Review Sample, Changes vs original, Transformation Log, Decisions"],
        ["States", "true = evidence; false = negative under the stated rule (reason given); null = unknown; value = number/category"],
        ["Historical availability", "historically_verified / historically_unverified / known_post_cutoff / not_time_sensitive per horizon (3m=R-90, 1m=R-30, 3w=R-21, 2w=R-14)"],
        ["Leakage-safe export", "only values that are verified or not time-sensitive at the cut-off; everything else left empty"],
        ["Sampling label", "sales band is never used in model tables"],
        ["Not claimed", "no statement about predictive value - needs a NOVI evaluation"],
    ]
    o_sheets = [(name, sheets[name][0], [[r.get(h, "") for h in sheets[name][0]] for r in sheets[name][1]]) for name in need]
    o_sheets += [("Data Quality Report", issue_head, issues), ("Review Queue", review_head, review),
                 ("Observations", obs_head, obs_rows), ("Event Facts", event_head, [list(e.values()) for e in events]),
                 ("Series Reconciliation", series_head, series_rows), ("Feature States", state_head, states),
                 ("Book features v2", wide_head2, wide_rows2), ("Feature Dictionary v2", dict_head, dict_rows),
                 ("Feature Quality", metric_head, metric_rows), ("NOVI Mapping", novi_head, novi_rows),
                 ("Model export (leakage-safe)", model_head, model_rows), ("Manual Review Sample", ["EAN", "Reason"], sample),
                 ("Changes vs original", ["Feature", "Change", "Books"], change_rows),
                 ("Transformation Log", log_head, log), ("Decisions", ["Area", "Question", "Affected features", "If unresolved"], decisions),
                 ("README v2", ["Item", "Content"], readme_rows)]
    xlsx = write_xlsx(out_dir / "dataset_quality_improved_v2.xlsx", o_sheets)
    write_csv(out_dir / "data_quality_issues.csv", issue_head, issues)
    write_csv(out_dir / "feature_dictionary_v2.csv", dict_head, dict_rows)
    write_csv(out_dir / "event_facts.csv", event_head, [list(e.values()) for e in events])
    write_csv(out_dir / "review_queue.csv", review_head, review)
    write_csv(out_dir / "feature_quality_metrics.csv", metric_head, metric_rows)
    write_csv(out_dir / "novi_feature_mapping.csv", novi_head, novi_rows)
    write_csv(out_dir / "transformation_log.csv", log_head, log)
    write_csv(out_dir / "model_export_leakage_safe.csv", model_head, model_rows)
    write_csv(out_dir / "feature_states.csv", state_head, states)
    with (out_dir / "canonical_facts.jsonl").open("w", encoding="utf-8") as fh:
        for c in sorted(canon.values(), key=lambda c: (c["ean"], c["attribute"], c["canonical_fact_id"])):
            fh.write(json.dumps(c, ensure_ascii=False) + "\n")
    profile.update({"observations": len(obs), "books": len(book_ids), "canonical_facts": len(canon), "events": len(events),
                    "review_items": len(review), "issues": len(issues), "features_v2": len(dict_rows),
                    "model_export_rows": len(model_rows), "model_features": len(model_feats)})
    (out_dir / "dataset_profile.json").write_text(json.dumps(profile, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    rec_count = Counter(r[17] for r in dict_rows)
    md = [f"# Data quality report — {VERSION}", "", f"Input: `{input_path.name}` (sha256 `{src_hash[:16]}…`, unchanged)", "",
          f"- Books: {len(book_ids)} · observations: {len(obs)} (all preserved, `obs_id` = worksheet row)",
          f"- Canonical facts: {len(canon)} ({multi} supported by more than one observation)",
          f"- Event facts: {len(events)} · series rows: {len(series_rows)} · review items: {len(review)}",
          f"- Features v2: {len(dict_rows)} → " + ", ".join(f"{k} {v}" for k, v in sorted(rec_count.items())), "",
          "## Issues (ranked)", "", "| ID | Severity | Sheet/column | Records | Explanation | Correction | Status |", "|---|---|---|---|---|---|---|"]
    md += [f"| {r[0]} | {r[1]} | {r[2]} / {r[3]} | {r[4]} | {r[6]} | {r[7]} | {r[9]} |" for r in issues]
    md += ["", "## Transformations", ""] + [f"- **{r[0]} {r[1]}** ({r[3]}): {r[2]}" for r in log]
    md += ["", "## Decisions needed", ""] + [f"- **{d[0]}:** {d[1]} — affects {d[2]}; if unresolved: {d[3]}" for d in decisions]
    (out_dir / "data_quality_report.md").write_text("\n".join(md), encoding="utf-8")
    return {"workbook": str(xlsx), "out_dir": str(out_dir), "books": len(book_ids), "observations": len(obs),
            "canonical_facts": len(canon), "events": len(events), "review_items": len(review), "issues": len(issues),
            "features_v2": len(dict_rows), "recommendation_v2": dict(rec_count), "model_features": len(model_feats),
            "states": dict(Counter(s[2] for s in states))}
