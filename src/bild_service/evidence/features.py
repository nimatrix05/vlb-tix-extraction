"""Feature registry: features are YAML files in `features/` built from observations with a small set of explicit,
tested operators (no code from YAML is ever executed). Adding a feature = adding a file; nothing in the scraper,
OCR or database changes. Changing a feature needs a new `version`; old values stay traceable.

Missing values: no evidence is NOT 'false'. A negative/zero value is only given when the capture's relevant
sources were fully read (`negative_requires`); otherwise the value is NULL (unknown).
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
from typing import Callable, Literal, Optional

from pydantic import BaseModel, Field, ValidationError, model_validator

from ..config import Settings
from ..db import now
from .observations import norm_value

CUSTOM: dict[str, Callable] = {}       # vetted Python functions for complex features: name -> fn


def register(name: str):
    def deco(fn):
        CUSTOM[name] = fn
        return fn
    return deco


class Rule(BaseModel):
    op: Literal["observation_exists", "first_value", "count_distinct", "max_value", "structured_value", "custom"]
    attribute: Optional[str] = None
    values: Optional[list[str]] = None                 # keep only these values (case-insensitive)
    groups: Optional[dict[str, list[str]]] = None      # count_distinct: group -> values
    priority: Optional[list[str]] = None               # first_value: preferred order of (mapped) values
    map: Optional[dict[str, str]] = None               # raw value -> category
    default_if_none: Optional[str] = None              # first_value: value when nothing found and sources complete
    reference_levels: Optional[list[str]] = None       # keep only these reference levels (None level always kept)
    exclude_reference_levels: Optional[list[str]] = None
    methods: Optional[list[str]] = None                # e.g. [ocr_rule, gemini, page_structure, colleague_import]
    exclude_ambiguous: bool = False                    # ignore observations still marked ambiguous
    function: Optional[str] = None                     # custom: registered function name

    @model_validator(mode="after")
    def _check(self):
        if self.op != "custom" and not self.attribute:
            raise ValueError(f"op {self.op} braucht 'attribute'")
        if self.op == "count_distinct" and not self.groups:
            raise ValueError("count_distinct braucht 'groups'")
        if self.op == "custom" and not self.function:
            raise ValueError("custom braucht 'function'")
        return self


class Coverage(BaseModel):
    sections_read: list[str] = Field(default_factory=list)   # images of these sections must all have OCR
    require_capture: bool = True


class FeatureDefinition(BaseModel):
    name: str = Field(pattern=r"^[a-z][a-z0-9_]{1,63}$")
    label: str
    type: Literal["boolean", "category", "integer", "number", "text"]
    version: str
    active: bool = True
    order: int = 100
    description: str = ""
    values: Optional[list[str]] = None                 # allowed categories
    rule: Rule
    negative_requires: Coverage = Field(default_factory=Coverage)

    def def_hash(self) -> str:
        return hashlib.sha256(json.dumps(self.model_dump(exclude={"active", "order"}), sort_keys=True).encode()).hexdigest()


def load_definitions(settings: Settings, conn: sqlite3.Connection | None = None) -> list[FeatureDefinition]:
    import yaml
    d = settings.path(settings.features_dir)
    defs, seen = [], set()
    for f in sorted(d.glob("*.yaml")) if d.exists() else []:
        data = yaml.safe_load(f.read_text(encoding="utf-8")) or []
        for item in data if isinstance(data, list) else [data]:
            try:
                fd = FeatureDefinition.model_validate(item)
            except ValidationError as e:
                raise ValueError(f"{f.name}: ungültige Merkmalsdefinition - {e.errors()[0]['msg']} "
                                 f"at {e.errors()[0]['loc']}") from None
            if fd.rule.op == "custom" and fd.rule.function not in CUSTOM:
                raise ValueError(f"{f.name}: eigene Funktion {fd.rule.function!r} ist nicht registriert")
            if fd.name in seen:
                raise ValueError(f"feature {fd.name} doppelt definiert")
            seen.add(fd.name)
            defs.append(fd)
    if conn is not None:
        for fd in defs:
            row = conn.execute("SELECT def_hash FROM feature_definitions WHERE name=? AND version=?",
                               (fd.name, fd.version)).fetchone()
            if row and row[0] != fd.def_hash():
                raise ValueError(f"feature {fd.name} v{fd.version} wurde geändert - Version erhöhen, damit alte Werte "
                                 "nachvollziehbar bleiben")
            if not row:
                conn.execute("INSERT INTO feature_definitions(name, version, def_hash, definition_json, created_at) "
                             "VALUES (?,?,?,?,?)", (fd.name, fd.version, fd.def_hash(),
                                                    json.dumps(fd.model_dump(), ensure_ascii=False), now()))
        conn.commit()
    return sorted(defs, key=lambda x: (x.order, x.name))


# ------------------------------------------------------------------------------------------- evaluation
def current_versions(conn, settings) -> dict[str, str]:
    from .observations import load_lexicon
    return {"ocr_rule": load_lexicon(settings).version + "|" + settings.ocr_params_version,
            "gemini": f"{settings.gemini_model}|{settings.gemini_prompt_version}"}


def capture_evidence(conn: sqlite3.Connection, capture: sqlite3.Row, versions: dict[str, str]) -> list[sqlite3.Row]:
    """Observations usable for this capture (point in time): images seen on this visit, this visit's page
    structure, and page/colleague data available by the end of the capture date."""
    end = capture["capture_date"] + "T23:59:59"
    rows = conn.execute(
        "SELECT * FROM observations o WHERE o.isbn13=? AND ("
        " (o.source_type='vlbtix_image' AND o.sha256 IN (SELECT sha256 FROM capture_images WHERE capture_id=?))"
        " OR o.capture_id=?"
        " OR (o.source_type<>'vlbtix_image' AND o.capture_id IS NULL AND"
        "     COALESCE(o.source_available_at, o.collected_at, '9999') <= ?))",
        (capture["isbn13"], capture["capture_id"], capture["capture_id"], end)).fetchall()
    return [r for r in rows if r["extraction_method"] not in versions or r["method_version"] == versions[r["extraction_method"]]]


def _covered(conn, capture, cov: Coverage, ocr_version: str) -> bool:
    """Negative values need a complete visit: at least one image saved, no failed downloads, and every image of
    the listed sections read by OCR."""
    imgs = conn.execute("SELECT section, sha256 FROM capture_images WHERE capture_id=?",
                        (capture["capture_id"],)).fetchall()
    if cov.require_capture and not imgs:
        return False
    lk = conn.execute("SELECT status FROM vlbtix_lookups WHERE isbn13=?", (capture["isbn13"],)).fetchone()
    if lk and lk[0] == "download_failed":
        return False
    for sec, sha in imgs:
        if any((sec or "").lower().startswith(s.lower()) for s in cov.sections_read):
            if not conn.execute("SELECT 1 FROM ocr_results WHERE sha256=? AND params_version=? AND status='completed'",
                                (sha, ocr_version)).fetchone():
                return False
    return True


def _filter(ev, rule: Rule) -> list:
    out = []
    want = {v.lower() for v in rule.values} if rule.values else None
    for o in ev:
        if o["attribute"] != rule.attribute:
            continue
        if rule.methods and o["extraction_method"] not in rule.methods:
            continue
        if rule.exclude_ambiguous and o["ambiguity"]:
            continue
        lvl = o["reference_level"]
        if rule.reference_levels and lvl is not None and lvl not in rule.reference_levels:
            continue
        if rule.exclude_reference_levels and lvl in rule.exclude_reference_levels:
            continue
        val = json.loads(o["value_json"]) if o["value_json"] else None
        if want is not None and norm_value(val) not in want:
            continue
        out.append((o, val))
    return out


def evaluate(fd: FeatureDefinition, ev: list, covered: bool):
    """-> (value, status, evidence_ids)"""
    r = fd.rule
    if r.op == "custom":
        return CUSTOM[r.function](fd, ev, covered)
    hits = _filter(ev, r)
    ids = [o["observation_id"] for o, _ in hits]
    neg_status = "value" if covered else "null_incomplete_source"
    if r.op == "observation_exists":
        if hits:
            return True, "value", ids
        return (False if covered else None), neg_status, []
    if r.op == "count_distinct":
        groups = {g for g, vals in r.groups.items() for _, v in hits if norm_value(v) in {x.lower() for x in vals}}
        if groups:
            return len(groups), "value", ids
        return (0 if covered else None), neg_status, []
    if r.op == "first_value":
        vals = [(r.map or {}).get(norm_value(v), norm_value(v)) for _, v in hits]
        if fd.values:
            vals = [v for v in vals if v in fd.values]
        if vals:
            order = r.priority or []
            best = sorted(vals, key=lambda v: order.index(v) if v in order else len(order))[0]
            return best, "value", ids
        if r.default_if_none is not None and covered:
            return r.default_if_none, "value", []
        return None, ("null_no_evidence" if covered else "null_incomplete_source"), []
    if r.op == "max_value":
        nums = []
        for o, v in hits:
            try:
                nums.append((float(v), o["observation_id"]))
            except (TypeError, ValueError):
                continue
        if nums:
            m = max(nums)
            val = int(m[0]) if fd.type == "integer" else m[0]
            return val, "value", [m[1]]
        return None, "null_no_evidence", []
    if r.op == "structured_value":
        if hits:
            o, v = sorted(hits, key=lambda h: h[0]["collected_at"] or "")[-1]
            return v, "value", [o["observation_id"]]
        return None, "null_no_evidence", []
    raise ValueError(r.op)


def compute_features(conn: sqlite3.Connection, settings: Settings, run_id: str) -> dict:
    from .captures import latest_captures
    defs = [d for d in load_definitions(settings, conn) if d.active]
    if not defs:
        return {"features": 0, "message": f"noch keine aktiven Merkmalsdefinitionen in {settings.features_dir}/"}
    versions = current_versions(conn, settings)
    caps = latest_captures(conn)
    n = 0
    for cap in caps:
        ev = capture_evidence(conn, cap, versions)
        for fd in defs:
            covered = _covered(conn, cap, fd.negative_requires, settings.ocr_params_version)
            val, status, ids = evaluate(fd, ev, covered)
            conn.execute("INSERT INTO feature_values(capture_id, capture_date, isbn13, feature, version, value_json, "
                         "status, evidence_ids_json, run_id, computed_at) VALUES (?,?,?,?,?,?,?,?,?,?) "
                         "ON CONFLICT(capture_id, feature, version) DO UPDATE SET value_json=excluded.value_json, "
                         "status=excluded.status, evidence_ids_json=excluded.evidence_ids_json, run_id=excluded.run_id, "
                         "computed_at=excluded.computed_at",
                         (cap["capture_id"], cap["capture_date"], cap["isbn13"], fd.name, fd.version,
                          None if val is None else json.dumps(val, ensure_ascii=False), status,
                          json.dumps(ids), run_id, now()))
            n += 1
    conn.commit()
    return {"features": len(defs), "captures": len(caps), "values_written": n}

