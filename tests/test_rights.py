"""approve-images: VLB-TIX images get "basis: approved" only with a recorded approval; history kept. Synthetic only."""
from __future__ import annotations

import json

import pytest

from bild_service import rights
from bild_service.cli import build_parser
from bild_service.evidence import db_service as dbs
from bild_service.evidence import katalog_export as kx
from bild_service.evidence.captures import section_of
from test_evidence import B1, B2, ev  # noqa: F401  (ev is a fixture)

REF = "IT/Recht (Test), 09.12.2026, Ticket 4711"
TESTING = "basis: Testing only, 5 books - approval pending (A. Singh, 17.11.2026)"


def notes(conn, table="images"):
    return {r[0]: r[1] for r in conn.execute(f"SELECT {'image_key' if table == 'images' else 'source_id'}, "
                                             f"rights_note FROM {table}")}


def test_marks_vlbtix_images_approved_keeps_history_and_section(ev, tmp_path):
    s, conn = ev
    conn.execute("UPDATE images SET rights_note=REPLACE(rights_note, 'basis: test approval', ?)", (TESTING,))
    conn.execute("UPDATE image_sources SET rights_note=REPLACE(rights_note, 'basis: test approval', ?)", (TESTING,))
    conn.execute("UPDATE images SET rights_note='delivered by publisher, contract 12' WHERE isbn13=? AND "
                 "image_id='img_001'", (B2,))                                   # not from VLB-TIX: untouched
    conn.commit()
    old, old_src = notes(conn), notes(conn, "image_sources")
    dry = rights.approve_images(conn, s, REF, dry_run=True)
    assert dry["images"] == 4 and dry["old_basis"] == {TESTING[7:]: 4} and notes(conn) == old
    assert "Probelauf" in dry["summary_text"]
    res = rights.approve_images(conn, s, REF)
    new = notes(conn)
    for k, note in old.items():
        if note.startswith("VLB-TIX section"):
            assert new[k].endswith("; basis: approved") and section_of(new[k]) == section_of(note)
        else:
            assert new[k] == note
    assert all(v.endswith("; basis: approved") for v in notes(conn, "image_sources").values())
    hist = conn.execute("SELECT table_name, old_note, new_note, reference FROM image_rights_changes").fetchall()
    assert len(hist) == res["images"] + res["image_sources"] == 4 + len(old_src)
    assert {h[3] for h in hist} == {REF} and all(TESTING in h[1] for h in hist)
    assert res["vlbtix_images_not_approved_now"] == 0
    assert rights.approve_images(conn, s, REF)["images"] == 0                  # nothing left to change
    # the DB-service delivery now treats them as released
    kx.export_katalog(conn, s, isbns=[B1], out_dir=str(tmp_path / "k"), archive=False)
    doc = json.loads((tmp_path / "k" / "produkte" / f"{B1}.json").read_text(encoding="utf-8"))
    imgs = [x for x in dbs.to_delivery(doc)["sources"] if x["source_type"] == "vlbtix_image" and "sha256" in x]
    assert imgs and all(x["archive_allowed"] is True for x in imgs)


def test_needs_a_real_approval_reference(ev):
    s, conn = ev
    for bad in ("", "ok", "approval pending (IT)", "Testing only, 5 books", "Freigabe ausstehend"):
        with pytest.raises(ValueError):
            rights.approve_images(conn, s, bad)
    assert not conn.execute("SELECT name FROM sqlite_master WHERE name='image_rights_changes'").fetchone()


def test_only_selected_books_and_cli():
    a = build_parser().parse_args(["approve-images", "--reference", REF, "--isbn", B1, "--dry-run"])
    assert a.cmd == "approve-images" and a.reference == REF and a.isbn == [B1] and a.dry_run
    with pytest.raises(SystemExit):
        build_parser().parse_args(["approve-images"])                          # reference is required
    assert rights.approved_note("VLB-TIX section 'Bühne: Herbst'; basis: Testing") == \
        "VLB-TIX section 'Bühne: Herbst'; basis: approved"


def test_isbn_filter_changes_only_that_book(ev):
    s, conn = ev
    res = rights.approve_images(conn, s, REF, isbns=[B1])
    assert res["images"] == 3 and res["books"] == 1
    left = conn.execute("SELECT DISTINCT isbn13 FROM images WHERE rights_note NOT LIKE '%basis: approved'").fetchall()
    assert B1 not in {r[0] for r in left} and B2 in {r[0] for r in left}
