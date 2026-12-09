"""export-katalog: one JSON per catalogue product, every fact stated once, images archived once per SHA-256.
Synthetic only (test_evidence fixtures): no network, no paid calls."""
from __future__ import annotations

import hashlib
import json
import shutil

import pytest

from conftest import ROOT
from bild_service.cli import build_parser
from bild_service.evidence import katalog_export as kx
from bild_service.evidence.captures import record_capture
from bild_service.evidence.observations import Observation, observe_pages, save
from test_evidence import B1, B2, B3, ev, run_all  # noqa: F401  (ev is a fixture)

PID = "a3329db189484d6c8c58afafb607d6d4"
PAGE = f"https://www.vlbtix.de/app/products/{PID}"
SCHEMA = ROOT / "docs" / "schema" / "katalogprodukt-v2.schema.json"
NOT_IN_ENTRIES = {"observation_id", "logical_key", "isbn13", "asin", "image_id", "source_key", "process_marker"}


@pytest.fixture
def kproj(ev):
    s, conn = ev
    conn.execute("UPDATE vlbtix_lookups SET product_page=? WHERE isbn13=?", (PAGE, B1))
    conn.execute("UPDATE images SET source_page=? WHERE isbn13=?", (PAGE, B1))
    conn.commit()
    run_all(s, conn, ["captures", "hashes", "ocr", "similarity", "filter", "observe"])
    shutil.copytree(ROOT / "docs" / "schema", s.root / "docs" / "schema")
    return s, conn


def snapshot(conn):
    """Content of every table the export reads, to prove it changes nothing."""
    h = hashlib.sha256()
    for t in ("books", "images", "captures", "capture_images", "observations", "ocr_results",
              "image_filter_decisions", "vlbtix_lookups", "preview_memberships", "book_vlbtix_info"):
        for r in conn.execute(f"SELECT * FROM {t} ORDER BY 1"):
            h.update(repr(tuple(r)).encode())
    return h.hexdigest()


def db_rows(conn, s, isbn, all_versions=False):
    """Stored observations the export must carry as findings (current versions, no processing notes)."""
    from bild_service.evidence.push_store import latest_versions
    cur = latest_versions(conn, list(kx.METHODS))
    markers = set(s.feature_store_skip_attributes)
    return {r["obs_key"]: dict(r) for r in conn.execute("SELECT * FROM observations WHERE isbn13=?", (isbn,))
            if r["attribute"] not in markers and (all_versions or (r["isbn13"], r["image_id"] or "",
                                                                   r["extraction_method"], r["method_version"]) in cur)}


def assert_restores(doc, rows):
    got = {r["obs_key"]: r for r in kx.restore_observations(doc)}
    assert set(got) == set(rows)
    for k, row in rows.items():
        g = got[k]
        for col in ("sha256", "image_id", "capture_id", "source_type", "source_id", "source_url", "collected_at",
                    "source_available_at", "attribute", "raw_text", "reference_level", "applies_to_current_book",
                    "extraction_method", "method_version", "ambiguity", "review_status", "created_at", "logical_key"):
            assert g[col] == row[col], (col, row["attribute"])
        assert g["value"] == json.loads(row["value_json"])
        assert g["evidence"] == (json.loads(row["evidence_json"]) if row["evidence_json"] else None)


def load(folder, isbn):
    return json.loads((folder / "produkte" / f"{isbn}.json").read_text(encoding="utf-8"))


def test_product_ids_and_evidence_type():
    ids = kx.product_ids("9783498007126", "https://www.vlbtix.de/app/products/A3329DB189484D6C8C58AFAFB607D6D4")
    assert ids == {"isbn10": "3498007122", "vlbtix_product_id": PID}                 # EAN = ISBN-13, not repeated
    assert kx.product_ids("9791012345678", None)["isbn10"] is None          # no ISBN-10 for 979
    ocr = "furihrebuchhandlungnewsletterwerbungdierzeitprintwerbung"
    assert kx.evidence_type("gemini", "Newsletter-Werbung DIE ZEIT", None, ocr) == "visible_text"
    assert kx.evidence_type("gemini", "Instagram logo and like icons", None, ocr) == "visual_observation"
    assert kx.evidence_type("ocr_rule", "Plakat", None, "") == "visible_text"
    assert kx.evidence_type("page_structure", "x", None, "") == "structured_field"
    assert kx.evidence_type("llm_manual", "X", {"evidence_type": "interpretation"}, "") == "interpretation"
    assert kx.source_key("9783498007126", "img_004", 7) == "bild:9783498007126:img_004"
    assert kx.source_key("9783498007126", None, 7) == "seite:9783498007126:7"
    assert kx.source_key("9783498007126", None, None) == "seite:9783498007126:buchdaten"


def test_each_fact_once_and_raw_rows_restorable(kproj, tmp_path):
    s, conn = kproj
    before = snapshot(conn)
    r = kx.export_katalog(conn, s, isbns=[B1], out_dir=str(tmp_path / "x"), created_at="2026-12-08T10:00:00+00:00")
    assert snapshot(conn) == before                                        # local data only read
    d = load(tmp_path / "x", B1)
    assert d["schema_version"] == "katalogprodukt-v2" and r["products"] == 1
    p = d["product"]
    assert p["isbn13"] == B1 and p["vlbtix_product_id"] == PID and "ean" not in p and "book_id" not in p
    assert "product_page" not in p["vlbtix_lookup"] and "isbn13" not in p["vlbtix_lookup"]
    # visits: no date copy, no product page copy, no image list (the images say where they were seen)
    assert d["captures"] and all(set(c) == {"capture_id", "captured_at", "method"} for c in d["captures"])
    imgs = [x for x in d["sources"] if x["source_type"] == "vlbtix_image"]
    assert imgs and all("source_page" not in x and "image_key" not in x and "source_kind" not in x for x in imgs)
    for x in imgs:                                  # OCR text once: in the blocks (none for an image without text)
        assert x["ocr"] and len(x["ocr"]) == 1 and "full_text" not in x["ocr"][0] and "word_count" not in x["ocr"][0]
    assert sum("blocks" in x["ocr"][0] for x in imgs) == 2
    # findings carry nothing their image or product already carries; every stored row comes back unchanged
    entries = [e for x in d["sources"] for f in x["findings"] for e in f["found_by"]]
    assert entries and not any(NOT_IN_ENTRIES & set(e) for e in entries)
    assert not any("sha256" in e or "source_url" in e for e in entries)
    assert_restores(d, db_rows(conn, s, B1))
    # processing notes: in the image's checks, not as findings
    assert not any(f["attribute"] == "ocr_word_count" for x in d["sources"] for f in x["findings"])
    assert all({"extraction_method": "ocr_rule"}.items() <= c.items() for x in imgs for c in x["checks"]
               if c["extraction_method"] == "ocr_rule")
    assert r["markers"] == conn.execute("SELECT COUNT(*) FROM observations WHERE isbn13=? AND attribute="
                                        "'ocr_word_count'", (B1,)).fetchone()[0]
    manifest = json.loads((tmp_path / "x" / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["totals"]["entries"] == len(entries) and f"{B1}.json" in manifest["files_sha256"]
    assert (tmp_path / "x" / SCHEMA.name).is_file()


def test_same_finding_from_two_methods_is_one_finding_and_versions(kproj, tmp_path):
    s, conn = kproj
    o = conn.execute("SELECT * FROM observations WHERE isbn13=? AND image_id='img_003' AND extraction_method="
                     "'ocr_rule' AND attribute!='ocr_word_count' ORDER BY observation_id LIMIT 1", (B1,)).fetchone()
    img = conn.execute("SELECT sha256 FROM images WHERE isbn13=? AND image_id='img_003'", (B1,)).fetchone()[0]
    val = json.loads(o["value_json"])
    gem = dict(isbn13=B1, sha256=img, image_id="img_003", source_type="vlbtix_image", source_id=f"{B1}_img_003",
               extraction_method="gemini", method_version="gemini-3.5-flash-lite|obs-v3")
    save(conn, Observation(attribute=o["attribute"], value=val.upper() if isinstance(val, str) else val,
                           raw_text="Newsletter-Werbung", evidence={"image_type": "marketing"},
                           reference_level="current_book", applies_to_current_book=True, **gem))
    save(conn, Observation(attribute="gemini_no_findings", value=True, **(gem | {"image_id": "img_002",
                                                                              "source_id": f"{B1}_img_002"})))
    old = Observation(**{**{k: o[k] for k in ("isbn13", "sha256", "image_id", "source_type", "source_id", "attribute",
                                              "raw_text", "extraction_method")},
                         "value": val, "method_version": "lex-v0|ocr-v1"})
    save(conn, old)                                                       # an older word list found it too
    conn.execute("UPDATE observations SET created_at='2026-01-01T00:00:00+00:00' WHERE method_version='lex-v0|ocr-v1'")
    conn.execute("UPDATE observations SET collected_at=(SELECT downloaded_at FROM images i WHERE i.isbn13="
                 "observations.isbn13 AND i.image_id=observations.image_id) WHERE extraction_method='gemini'")
    conn.commit()

    r = kx.export_katalog(conn, s, isbns=[B1], out_dir=str(tmp_path / "x"))
    d = load(tmp_path / "x", B1)
    src = next(x for x in d["sources"] if x.get("image_id") == "img_003")
    f = next(f for f in src["findings"] if f["attribute"] == o["attribute"] and f["value"] == val)
    assert [e["extraction_method"] for e in f["found_by"]] == ["ocr_rule", "gemini"]   # one finding, both methods
    g = f["found_by"][1]
    assert "evidence" not in g and g["evidence_type"] in ("visible_text", "visual_observation")
    if isinstance(val, str):
        assert g["value"] == val.upper()                                  # own spelling kept where it differs
    ck = {c["method_version"]: c for c in src["checks"]}
    assert ck["gemini-3.5-flash-lite|obs-v3"]["image_type"] == "marketing"   # once per check, not per finding
    assert "lex-v0|ocr-v1" not in ck and r["older_versions_left_out"] >= 1 and r["merged"] >= 1
    two = next(x for x in d["sources"] if x.get("image_id") == "img_002")
    assert {"extraction_method": "gemini", "result": "no_findings"}.items() <= \
        next(c for c in two["checks"] if c["extraction_method"] == "gemini").items()
    assert_restores(d, db_rows(conn, s, B1))

    kx.export_katalog(conn, s, isbns=[B1], out_dir=str(tmp_path / "all"), all_versions=True)
    a = load(tmp_path / "all", B1)
    src = next(x for x in a["sources"] if x.get("image_id") == "img_003")
    f = next(f for f in src["findings"] if f["attribute"] == o["attribute"] and f["value"] == val)
    flags = {e["method_version"]: e["current_version"] for e in f["found_by"]}
    assert flags["lex-v0|ocr-v1"] is False and flags[o["method_version"]] is True
    assert a["export"]["all_versions"] is True
    assert_restores(a, db_rows(conn, s, B1, all_versions=True))


def test_page_records_stated_once(kproj, tmp_path):
    s, conn = kproj
    cap = conn.execute("SELECT capture_id, captured_at FROM captures WHERE isbn13=?", (B1,)).fetchone()
    seen = cap["captured_at"]
    for date in ("01.03.2027", "01.09.2026"):        # same name twice: only the first can be a finding
        conn.execute("INSERT INTO preview_memberships(isbn13, preview_name, preview_publisher, preview_date, "
                     "product_count, preview_url, seen_at) VALUES (?,?,?,?,?,?,?)",
                     (B1, "Frühjahrsvorschau", "Verlag A", date, 12, "https://www.vlbtix.de/app/presentations/x", seen))
    conn.execute("INSERT INTO book_vlbtix_info(isbn13, series_name, volume, price_eur, release_date, availability, "
                 "seen_at) VALUES (?,?,?,?,?,?,?)", (B1, "Reihe X", 2, 24.0, "01.03.2027", "Lieferbar", seen))
    observe_pages(conn)
    conn.commit()
    new = record_capture(conn, B1, PAGE, [], ["Bühne", "Neuer Abschnitt"], captured_at="2026-12-05T09:00:00+00:00")
    conn.commit()                                     # a visit not evaluated yet: its sections stay on the visit
    kx.export_katalog(conn, s, isbns=[B1], out_dir=str(tmp_path / "x"))
    d = load(tmp_path / "x", B1)
    caps = {c["capture_id"]: c for c in d["captures"]}
    assert "sections" not in caps[cap["capture_id"]]                     # stated by page_section_present
    assert caps[new]["sections"] == ["Bühne", "Neuer Abschnitt"]
    info = d["product"]["vlbtix_info"]
    assert "series_name" not in info and "volume" not in info and info["price_eur"] == 24.0
    listed = [f for x in d["sources"] for f in x["findings"] if f["attribute"] == "preview_listing"]
    assert len(listed) == 1 and "raw_text" not in listed[0]["found_by"][0]          # built from value + evidence
    left = d["page_data"]["previews"]
    assert len(left) == 1 and left[0]["preview_name"] == "Frühjahrsvorschau" and "isbn13" not in left[0]
    assert left[0]["preview_date"] != listed[0]["found_by"][0]["evidence"]["preview_date"]
    assert_restores(d, db_rows(conn, s, B1))


def test_archive_once_per_sha_and_keeps_every_edition(kproj, tmp_path):
    s, conn = kproj
    # B2 shows the same picture as B1 (same file content) -> one archive file, two sources
    one = conn.execute("SELECT * FROM images WHERE isbn13=? ORDER BY image_id LIMIT 1", (B1,)).fetchone()
    dst = s.path(s.images_dir) / B2 / "img_009.png"
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy(s.path(s.images_dir) / one["local_path"], dst)
    conn.execute("INSERT INTO images(image_key, isbn13, image_id, source_url, local_path, sha256, width, height, format, "
                 "bytes, downloaded_at, rights_note) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                 (f"{B2}_img_009", B2, "img_009", "https://api.vlb.de/x", f"{B2}/img_009.png", one["sha256"],
                  one["width"], one["height"], one["format"], one["bytes"], one["downloaded_at"], one["rights_note"]))
    conn.commit()
    r = kx.export_katalog(conn, s, isbns=[B1, B2], out_dir=str(tmp_path / "y"))
    n_files = len({i["sha256"] for i in conn.execute("SELECT sha256 FROM images WHERE isbn13 IN (?,?)", (B1, B2))})
    archive = s.path(s.image_archive_dir)
    stored = [f for f in archive.rglob("*") if f.is_file()]
    assert len(stored) == n_files == r["archived"]
    for f in stored:                                                       # file content = its name
        assert hashlib.sha256(f.read_bytes()).hexdigest() == f.stem
    refs = {}
    for e in (B1, B2):
        for src in load(tmp_path / "y", e)["sources"]:
            if src.get("sha256") == one["sha256"]:
                refs[e] = src["storage_ref"]
    assert refs[B1] == refs[B2] and (archive / refs[B1]).is_file()        # both editions keep their link
    r2 = kx.export_katalog(conn, s, isbns=[B1, B2], out_dir=str(tmp_path / "z"))
    assert r2["archived"] == 0 and r2["present"] == n_files                # second run adds nothing


def test_selection_and_schema(kproj, tmp_path):
    s, conn = kproj
    with pytest.raises(ValueError, match="Bücher wählen"):
        kx.export_katalog(conn, s, out_dir=str(tmp_path / "a"))
    with pytest.raises(ValueError, match="nicht in Ihrer Buchliste"):
        kx.export_katalog(conn, s, isbns=["9783498007126"], out_dir=str(tmp_path / "a"))
    r = kx.export_katalog(conn, s, all_books=True, out_dir=str(tmp_path / "b"), archive=False)
    assert r["products"] == 3 and r["not_archived"] == r["image_sources"]
    assert {f.stem for f in (tmp_path / "b" / "produkte").glob("*.json")} == {B1, B2, B3}
    assert kx.export_katalog(conn, s, since="2999-01-01", out_dir=str(tmp_path / "c"))["products"] == 0
    kx.export_katalog(conn, s, all_books=True, out_dir=str(tmp_path / "d"), archive=False, all_versions=True)
    jsonschema = pytest.importorskip("jsonschema")
    schema = json.loads(SCHEMA.read_text(encoding="utf-8"))
    for folder in ("b", "d"):
        for f in (tmp_path / folder / "produkte").glob("*.json"):
            jsonschema.validate(json.loads(f.read_text(encoding="utf-8")), schema)


def test_cli_parses_export_katalog():
    a = build_parser().parse_args(["export-katalog", "--asin", "3498007122", "--asin", "1836095317", "--no-images",
                                   "--all-versions"])
    assert a.cmd == "export-katalog" and a.asin == ["3498007122", "1836095317"] and a.no_images and a.all_versions
    assert not build_parser().parse_args(["export-katalog", "--all"]).all_versions
