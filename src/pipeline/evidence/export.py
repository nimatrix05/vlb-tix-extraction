"""Exports: NOVI file (DATE + ASIN + active features), evidence/audit file, all OCR text and all observations.

DATE = capture date (the day the VLB-TIX page was visited). collected_at and source_available_at are kept in
the evidence export; data seen on a later visit is never moved to an earlier DATE.
"""
from __future__ import annotations

import csv
import json
import re
import sqlite3
from collections import Counter
from pathlib import Path

from ..config import Settings
from ..db import now
from ..util import csv_safe, write_csv

EXPORT_SCHEMA = "novi-export-v1"


def _cell(fd_type: str, value_json: str | None) -> str:
    if value_json is None:
        return ""
    v = json.loads(value_json)
    if v is None:
        return ""
    if fd_type == "boolean":
        return "1" if v else "0"
    if fd_type in ("integer", "number"):
        return str(v)
    return csv_safe(v)


def export_novi(conn: sqlite3.Connection, settings: Settings, run_id: str) -> dict:
    from .captures import latest_captures
    from .features import load_definitions
    defs = [d for d in load_definitions(settings, conn) if d.active]
    out_dir = settings.path(settings.outputs_dir) / "novi"
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = now()[:10]
    path = out_dir / f"novi_features_{stamp}_{run_id[-6:]}.csv"
    asin = {r[0]: r[1] for r in conn.execute("SELECT isbn13, asin FROM books")}
    header = ["DATE", "ASIN"] + [d.name for d in defs]
    rows, seen, no_asin, dupes = [], set(), [], []
    nulls = Counter()
    evidence = []
    for cap in latest_captures(conn):
        a = (asin.get(cap["isbn13"]) or "").strip()
        if not re.fullmatch(r"[0-9A-Z]{10}", a):
            no_asin.append(cap["isbn13"])
            continue
        key = (cap["capture_date"], a)
        if key in seen:
            dupes.append(key)
            continue
        seen.add(key)
        row = [cap["capture_date"], a]
        for d in defs:
            fv = conn.execute("SELECT value_json, status, evidence_ids_json FROM feature_values WHERE capture_id=? AND "
                              "feature=? AND version=?", (cap["capture_id"], d.name, d.version)).fetchone()
            cell = _cell(d.type, fv[0] if fv else None)
            nulls[d.name] += cell == ""
            row.append(cell)
            if fv and fv[2] and fv[2] != "[]":
                evidence.append({"DATE": cap["capture_date"], "ASIN": a, "isbn13": cap["isbn13"], "feature": d.name,
                                 "version": d.version, "value": json.loads(fv[0]) if fv[0] else None,
                                 "status": fv[1], "observation_ids": json.loads(fv[2])})
        rows.append(row)
    with open(path, "w", encoding="utf-8", newline="") as fh:     # UTF-8, ASIN as text, empty = unknown
        w = csv.writer(fh, delimiter=",", quoting=csv.QUOTE_MINIMAL)
        w.writerow(header)
        w.writerows(rows)
    ev_path = path.with_name(path.stem + "_evidence.jsonl")
    with open(ev_path, "w", encoding="utf-8") as fh:
        for e in evidence:
            ids = e["observation_ids"][:20]
            q = ",".join("?" * len(ids))
            e["observations"] = [dict(r) for r in conn.execute(
                f"SELECT observation_id, attribute, value_json, raw_text, reference_level, extraction_method, "
                f"method_version, source_id, collected_at, source_available_at FROM observations "
                f"WHERE observation_id IN ({q})", ids)] if ids else []
            fh.write(json.dumps(e, ensure_ascii=False) + "\n")
    report = {"schema": EXPORT_SCHEMA, "run_id": run_id, "file": str(path.relative_to(settings.root)),
              "rows": len(rows), "features": {d.name: d.version for d in defs},
              "null_share": {d.name: round(nulls[d.name] / len(rows), 3) if rows else None for d in defs},
              "skipped_without_asin": len(no_asin), "duplicate_date_asin": len(dupes),
              "evidence_file": str(ev_path.relative_to(settings.root)), "date_meaning": "capture date (UTC)"}
    path.with_name(path.stem + "_report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2),
                                                         encoding="utf-8")
    return report


def export_text_and_observations(conn: sqlite3.Connection, settings: Settings) -> dict:
    """Everything extracted, for browsing and for finding new features: one row per book image with its OCR text,
    and one row per observation."""
    from .captures import section_of
    out_dir = settings.path(settings.outputs_dir) / "evidence"
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = now()[:10]
    rows = []
    for isbn, img, sha, note, asin, eng, wc, ms, text in conn.execute(
            "SELECT i.isbn13, i.image_id, i.sha256, i.rights_note, b.asin, o.engine, o.word_count, o.mean_score, "
            "o.full_text FROM images i LEFT JOIN books b ON b.isbn13=i.isbn13 LEFT JOIN ocr_results o ON "
            "o.sha256=i.sha256 AND o.status='completed' AND o.params_version=? ORDER BY i.isbn13, i.image_id, o.engine",
            (settings.ocr_params_version,)):
        rows.append([asin or "", isbn, img, section_of(note), sha[:12], eng or "", wc if wc is not None else "",
                     ms if ms is not None else "", csv_safe((text or "").replace("\n", " | "))])
    f1 = out_dir / f"ocr_text_{stamp}.csv"
    write_csv(f1, ["asin", "isbn13", "image_id", "section", "sha256", "engine", "word_count", "ocr_score", "text"],
              rows)
    obs = [[r[0] or "", r[1], r[2] or "", r[3], csv_safe(r[4]), csv_safe(r[5] or ""), r[6] or "", r[7] or "",
            r[8], r[9], r[10] or "", r[11] or ""] for r in conn.execute(
        "SELECT asin, isbn13, image_id, attribute, value_json, raw_text, reference_level, ambiguity, "
        "extraction_method, method_version, collected_at, source_type FROM observations ORDER BY isbn13, attribute")]
    f2 = out_dir / f"observations_{stamp}.csv"
    write_csv(f2, ["asin", "isbn13", "image_id", "attribute", "value", "evidence_text", "reference_level",
                   "ambiguity", "method", "method_version", "collected_at", "source_type"], obs)
    return {"ocr_text_file": str(Path(f1).relative_to(settings.root)), "ocr_rows": len(rows),
            "observations_file": str(Path(f2).relative_to(settings.root)), "observation_rows": len(obs)}
