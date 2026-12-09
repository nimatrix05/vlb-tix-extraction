"""export-transfer: Excel description of all raw data the Bild workflow saves (synthetic data, offline)."""
from __future__ import annotations

import json

from openpyxl import load_workbook

from bild_service.cli import build_parser
from bild_service.evidence import transfer as tr
from test_evidence import B1, B2, B3, ev  # noqa: F401  (ev is a fixture)
from test_katalog_export import kproj  # noqa: F401  (fixture)


def sheet(wb, name):
    rows = list(wb[name].iter_rows(values_only=True))
    return [dict(zip(rows[0], r)) for r in rows[1:]]


def test_transfer_describes_all_raw_data(kproj, tmp_path):  # noqa: F811
    s, conn = kproj
    before = conn.execute("SELECT COUNT(*), MAX(observation_id) FROM observations").fetchone()
    r = tr.export_transfer(conn, s, out_dir=str(tmp_path / "t"), example=B1, created_at="2026-12-08T12:00:00+00:00")
    assert tuple(conn.execute("SELECT COUNT(*), MAX(observation_id) FROM observations").fetchone()) == tuple(before)
    assert r["products"] == 3 and r["example"] == B1
    wb = load_workbook(tmp_path / "t" / tr.WORKBOOK, read_only=True)
    assert wb.sheetnames == ["Übersicht", "Struktur", "Felder", "Attribute", "Werte", "Evidenz", "Checks",
                             "Lokale Tabellen", f"Beispiel {B1}"]
    # fields: every block with fill rate, observed type, length and examples
    fields = {(f["Block"], f["Feld"]): f for f in sheet(wb, "Felder")}
    isbn = fields[("product", "isbn13")]
    assert isbn["gefüllt %"] == 100 and isbn["Anzahl"] == 3 and isbn["max. Länge"] == 13 and isbn["Bedeutung"]
    for key in (("bild", "sha256"), ("bild", "section"), ("blocks", "text"), ("findings", "attribute"),
                ("found_by", "obs_key"), ("found_by", "extraction_method"), ("captures", "captured_at")):
        assert key in fields and fields[key]["Bedeutung"], key
    assert fields[("found_by", "created_at")]["Typ (beobachtet)"] == "Datum/Zeit"
    # attributes and values from the findings, with counts and an example quote
    attrs = {a["Attribut"]: a for a in sheet(wb, "Attribute")}
    rows = conn.execute("SELECT attribute, COUNT(DISTINCT isbn13) FROM observations WHERE extraction_method="
                        "'ocr_rule' AND attribute!='ocr_word_count' GROUP BY 1").fetchall()
    assert rows
    for attr, books in rows:
        assert attr in attrs and attrs[attr]["Bücher"] == books and attrs[attr]["Bedeutung"]
        assert "Wortliste" in attrs[attr]["Herkunft"] and attrs[attr]["Beispiel-Zitat"]
    assert "ocr_word_count" not in attrs                                    # processing notes are checks
    values = sheet(wb, "Werte")
    assert sum(v["Befunde"] for v in values) == sum(a["Befunde"] for a in attrs.values())
    assert any(c["Methode"] == "ocr_rule" for c in sheet(wb, "Checks"))
    assert any(e["Methode"] == "ocr_rule" and e["Schlüssel"] == "block" for e in sheet(wb, "Evidenz"))
    # local tables: what is stored where, with row counts and schema comments
    local = sheet(wb, "Lokale Tabellen")
    obs = [x for x in local if x["Tabelle"] == "observations"]
    assert obs[0]["Zeilen"] == before[0] and obs[0]["Rolle"] == "Rohdaten" and obs[0]["im Export als"]
    assert any(x["Spalte"] == "obs_key" and "idempotent" in (x["Kommentar im Schema"] or "") for x in obs)
    # the example book, in the workbook and as the export JSON
    ex = json.loads((tmp_path / "t" / f"beispiel_{B1}.json").read_text(encoding="utf-8"))
    assert ex["product"]["isbn13"] == B1 and ex["schema_version"] == "katalogprodukt-v2"
    n_entries = sum(len(f["found_by"]) for src in ex["sources"] for f in src["findings"])
    assert len(sheet(wb, f"Beispiel {B1}")) == n_entries > 0
    overview = {o["Thema"]: o["Inhalt"] for o in sheet(wb, "Übersicht")}
    assert overview["Buchausgaben"] == 3 and "data/pipeline.db" in overview["Speicherort 1: lokale Datenbank"]


def test_transfer_default_example_and_cli(kproj, tmp_path):  # noqa: F811
    s, conn = kproj
    r = tr.export_transfer(conn, s, out_dir=str(tmp_path / "d"))
    assert r["example"] in (B1, B2, B3) and (tmp_path / "d" / f"beispiel_{r['example']}.json").is_file()
    a = build_parser().parse_args(["export-transfer", "--example", "3498007122", "--all-versions"])
    assert a.cmd == "export-transfer" and a.example == "3498007122" and a.all_versions
    assert build_parser().parse_args(["export-transfer"]).out is None
