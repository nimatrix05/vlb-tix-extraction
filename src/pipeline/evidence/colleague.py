"""Adapter for the colleague's page-snapshot / page-text workflow (kept as a separate system).

Common data contract (CSV with ; or , or JSON list), one row per fact - see docs/data_contract.md:
asin, isbn, source_type, source_id, source_url, collected_at, source_available_at, attribute, value,
evidence_text, reference_level, extraction_method, review_status, schema_version
"""
from __future__ import annotations

import csv
import io
import json
import sqlite3
from collections import defaultdict
from pathlib import Path

from ..isbn import to_isbn13
from ..util import write_csv
from .observations import Observation, norm_value, save

CONTRACT_VERSION = "obs-contract-v1"
REQUIRED = ("source_type", "attribute", "value")


def _rows(path: Path) -> list[dict]:
    text = path.read_text(encoding="utf-8-sig")
    if path.suffix.lower() == ".json":
        data = json.loads(text)
        return data["observations"] if isinstance(data, dict) else data
    dialect = csv.Sniffer().sniff(text.splitlines()[0], delimiters=";,\t")
    return list(csv.DictReader(io.StringIO(text), dialect=dialect))


def import_observations(conn: sqlite3.Connection, settings, path: Path) -> dict:
    by_asin = {r[0]: r[1] for r in conn.execute("SELECT asin, isbn13 FROM books WHERE asin IS NOT NULL")}
    new, unresolved, invalid = 0, [], []
    for i, r in enumerate(_rows(path), 1):
        r = {k.strip().lower(): (v.strip() if isinstance(v, str) else v) for k, v in r.items() if k}
        if any(not r.get(k) and r.get(k) != 0 for k in REQUIRED):
            invalid.append((i, "missing source_type/attribute/value"))
            continue
        isbn = to_isbn13(str(r.get("isbn") or "")) or by_asin.get(str(r.get("asin") or ""))
        if not isbn:
            unresolved.append((i, r.get("asin"), r.get("isbn")))
            continue
        val = r["value"]
        if isinstance(val, str):
            try:
                val = json.loads(val)
            except ValueError:
                pass
        try:
            ok = save(conn, Observation(
                isbn13=isbn, asin=str(r.get("asin") or "") or None, attribute=str(r["attribute"]).strip().lower(),
                value=val, source_type=r["source_type"], source_id=r.get("source_id"), source_url=r.get("source_url"),
                collected_at=r.get("collected_at"), source_available_at=r.get("source_available_at"),
                raw_text=(r.get("evidence_text") or "")[:1000] or None, reference_level=r.get("reference_level") or None,
                extraction_method="colleague_import",
                method_version=f"{r.get('extraction_method') or 'unknown'}|{r.get('schema_version') or CONTRACT_VERSION}",
                review_status=r.get("review_status") or "candidate"))
            new += ok
        except ValueError as e:
            invalid.append((i, str(e).splitlines()[0][:200]))
    conn.commit()
    out = settings.path(settings.outputs_dir)
    if unresolved:
        write_csv(out / "observations_unresolved_ids.csv", ["row", "asin", "isbn"], unresolved)
    if invalid:
        write_csv(out / "observations_invalid_rows.csv", ["row", "problem"], invalid)
    return {"file": path.name, "observations_new": new, "unresolved_ids": len(unresolved), "invalid_rows": len(invalid)}


def conflicts(conn: sqlite3.Connection, single_valued: list[str]) -> list[dict]:
    """Same book + single-valued attribute with different values from different sources - shown, not overwritten."""
    if not single_valued:
        return []
    q = ",".join("?" * len(single_valued))
    vals: dict[tuple[str, str], dict[str, set]] = defaultdict(lambda: defaultdict(set))
    for isbn, attr, vj, method in conn.execute(
            f"SELECT isbn13, attribute, value_json, extraction_method FROM observations WHERE attribute IN ({q})",
            single_valued):
        vals[(isbn, attr)][norm_value(json.loads(vj) if vj else None)].add(method)
    return [{"isbn13": k[0], "attribute": k[1], "values": {v: sorted(m) for v, m in d.items()}}
            for k, d in vals.items() if len(d) > 1]
