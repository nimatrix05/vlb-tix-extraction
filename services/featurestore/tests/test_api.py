"""API tests against a real PostgreSQL (set FS_TEST_DATABASE_URL to an empty test database; it is wiped)."""
from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
URL = os.environ.get("FS_TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not URL, reason="FS_TEST_DATABASE_URL not set")

if URL:
    import psycopg
    from fastapi.testclient import TestClient
    from psycopg.rows import dict_row

    from featurestore.api import create_app
    from featurestore.auth import create_token
    from featurestore.config import Config

ISBN, ASIN = "9783426521250", "3426521253"
ISBN2 = "9783839898024"


def fact(**kw):
    base = {"producer": "bild", "isbn13": ISBN, "asin": ASIN, "source_type": "vlbtix_image",
            "source_id": f"{ISBN}_img_003", "section": "Marketing", "snapshot_date": "2026-12-04",
            "collected_at": "2026-12-04T09:22:31Z", "attribute": "pos_material", "value": "tower",
            "evidence_text": "Powertower mit 60 Exemplaren", "reference_level": "current_book", "method": "gemini",
            "method_version": "gemini-3.5-flash-lite|obs-v3", "schema_version": "obs-contract-v2"}
    base.update(kw)
    return base


@pytest.fixture
def api():
    with psycopg.connect(URL, autocommit=True) as conn:
        conn.execute("DROP SCHEMA public CASCADE; CREATE SCHEMA public;")
    app = create_app(Config(database_url=URL, max_batch=50, max_page=3))
    with TestClient(app) as client:
        with psycopg.connect(URL, row_factory=dict_row) as conn:
            tokens = {"bild": create_token(conn, "bild-test", ["read", "write:facts"], "bild"),
                      "text": create_token(conn, "text-test", ["read", "write:facts"], "text"),
                      "reader": create_token(conn, "reader", ["read"], None)}
            conn.commit()
        yield client, {k: {"Authorization": f"Bearer {v}"} for k, v in tokens.items()}


def test_health_and_auth(api):
    c, h = api
    r = c.get("/v1/health").json()
    assert r["status"] == "ok" and r["migrations"] == ["001_init"] and "obs-contract-v2" in r["contracts"]
    assert c.post("/v1/observations:batch", json={"observations": []}).status_code == 401
    assert c.post("/v1/observations:batch", json={"observations": []},
                  headers={"Authorization": "Bearer fs_wrong"}).status_code == 401
    assert c.post("/v1/observations:batch", json={"observations": [fact()]}, headers=h["reader"]).status_code == 403
    assert c.get("/v1/attributes", headers=h["reader"]).status_code == 200


def test_facts_snapshots_duplicates_and_row_errors(api):
    c, h = api
    rows = [fact(), fact(attribute="advertising_channel", value="paid_social_online",
                         evidence_text="Massive Digital- und Social-Media-Kampagne"),
            fact(),                                             # same fact again in the same batch
            fact(isbn13="9783426521251"),                       # wrong check digit
            fact(reference_level="somebody"),                   # not a reference level
            fact(producer="text"),                              # not this token's producer
            {k: v for k, v in fact().items() if k != "method_version"}]   # v2 needs method_version
    r = c.post("/v1/observations:batch", json={"observations": rows}, headers=h["bild"]).json()
    assert (r["accepted"], r["duplicate"], r["rejected"]) == (2, 1, 4)
    reasons = {x["index"]: x.get("reason", "") for x in r["results"]}
    assert "check digit" in reasons[3] and "reference_level" in reasons[4] and "producer" in reasons[5]
    assert "method_version" in reasons[6]
    again = c.post("/v1/observations:batch", json={"observations": rows[:2]}, headers=h["bild"]).json()
    assert again["duplicate"] == 2 and again["accepted"] == 0
    snaps = c.get("/v1/snapshots", params={"asin": ASIN}, headers=h["reader"]).json()["snapshots"]
    assert len(snaps) == 1 and snaps[0]["snapshot_date"] == "2026-12-04" and snaps[0]["facts"] == 2
    # a re-extraction with a new prompt version adds a new fact to the SAME snapshot (the image was seen that day)
    r = c.post("/v1/observations:batch", json={"observations": [fact(method_version="gemini-3.5-flash-lite|obs-v4")]},
               headers=h["bild"]).json()
    assert r["accepted"] == 1
    snaps = c.get("/v1/snapshots", params={"isbn13": ISBN}, headers=h["reader"]).json()["snapshots"]
    assert len(snaps) == 1 and snaps[0]["facts"] == 3
    # a later capture -> a new snapshot (new DATE)
    c.post("/v1/observations:batch", json={"observations": [fact(snapshot_date="2026-12-11",
                                                                 collected_at="2026-12-11T08:00:00Z")]},
           headers=h["bild"])
    assert len(c.get("/v1/snapshots", params={"asin": ASIN}, headers=h["reader"]).json()["snapshots"]) == 2


def test_asin_linked_later_and_merge(api):
    c, h = api
    # Bild knows only the ISBN, Text only the ASIN -> two book rows ...
    c.post("/v1/observations:batch", json={"observations": [fact(asin=None)]}, headers=h["bild"])
    c.post("/v1/observations:batch", json={"observations": [fact(
        producer="text", isbn13=None, source_type="vlbtix_page_text", source_id="snap_1", method="page_parser",
        method_version="pp-v2", attribute="reading_motive_main", value="Spannung", section="Bibliografie")]},
        headers=h["text"])
    assert c.get("/v1/snapshots", params={"isbn13": ISBN}, headers=h["reader"]).json()["snapshots"][0]["asin"] is None
    # ... until the ISBN-ASIN pair arrives: one book, all facts under the ASIN
    r = c.put("/v1/books", json={"books": [{"isbn13": ISBN, "asin": ASIN, "title": "Der Nachbar",
                                            "author": "Sebastian Fitzek", "release_date": "30.12.2026"}]},
              headers=h["bild"]).json()
    assert r["accepted"] == 1
    ev = c.get(f"/v1/books/{ASIN}/evidence", params={"date": "2026-12-31"}, headers=h["reader"]).json()
    assert ev["book"]["isbn13"] == ISBN and ev["book"]["release_date"] == "2026-12-30"
    assert set(ev["facts"]) == {"pos_material", "reading_motive_main"}
    # a contradicting pair is refused, nothing changes
    r = c.put("/v1/books", json={"books": [{"isbn13": ISBN, "asin": "B0TESTTEST"}]}, headers=h["bild"]).json()
    assert r["rejected"] == 1 and "stored with ASIN" in r["results"][0]["reason"]


def test_coverage_evidence_by_date_and_catalog(api):
    c, h = api
    c.post("/v1/observations:batch", json={"observations": [
        fact(), fact(snapshot_date="2026-12-11", collected_at="2026-12-11T08:00:00Z", attribute="event_mention",
                     value="lesung", evidence_text="Lesereise"),
        fact(attribute="bestseller_claim", value="spiegel", reference_level="author", evidence_text="SPIEGEL-Bestsellerautor",
             available_at="2026-12-20")]}, headers=h["bild"])
    r = c.put("/v1/coverage", json={"coverage": [
        {"producer": "bild", "isbn13": ISBN, "snapshot_date": "2026-12-04",
         "sections": {"Marketing": "complete", "Bühne": "partial"}, "items_total": 5, "items_read": 4,
         "gemini_mode": "ambiguous_only", "versions": {"ocr": "ocr-v1"}},
        {"producer": "bild", "isbn13": ISBN, "snapshot_date": "2026-12-04", "sections": {"Marketing": "maybe"}}]},
        headers=h["bild"]).json()
    assert r["accepted"] == 1 and r["rejected"] == 1
    ev = c.get(f"/v1/books/{ISBN}/evidence", params={"date": "2026-12-05"}, headers=h["reader"]).json()
    assert set(ev["facts"]) == {"pos_material"}              # later capture and not-yet-available facts left out
    assert ev["coverage"][0]["sections"]["Bühne"] == "partial"
    ev = c.get(f"/v1/books/{ISBN}/evidence", params={"date": "2026-12-31"}, headers=h["reader"]).json()
    assert set(ev["facts"]) == {"pos_material", "event_mention", "bestseller_claim"}
    cat = {a["attribute"]: a for a in c.get("/v1/attributes", headers=h["reader"]).json()["attributes"]}
    assert cat["pos_material"]["facts"] == 1 and cat["pos_material"]["top_values"][0]["value"] == "tower"
    assert cat["bestseller_claim"]["reference_levels"] == {"author": 1}
    assert cat["event_mention"]["first_date"] == "2026-12-11"


def test_paging_filters_and_v1_rows(api):
    c, h = api
    rows = [fact(source_id=f"{ISBN}_img_00{i}", evidence_text=f"text {i}") for i in range(5)]
    v1 = {"isbn": "3426521253", "source_type": "vlbtix_page_text", "collected_at": "2026-12-04T10:00:00",
          "attribute": "reading_motive_main", "value": "Spannung", "extraction_method": "page_parser",
          "schema_version": "obs-contract-v1"}
    assert c.post("/v1/observations:batch", json={"observations": rows}, headers=h["bild"]).json()["accepted"] == 5
    r = c.post("/v1/observations:batch", json={"observations": [v1]}, headers=h["text"]).json()
    assert r["accepted"] == 1, r                                 # ISBN-10 -> 13, producer from the token
    seen, cursor = [], 0
    while cursor is not None:
        page = c.get("/v1/observations", params={"producer": "bild", "cursor": cursor}, headers=h["reader"]).json()
        seen += page["observations"]
        cursor = page["next_cursor"]
    assert len(seen) == 5 and all(o["isbn13"] == ISBN for o in seen)
    t = c.get("/v1/observations", params={"producer": "text"}, headers=h["reader"]).json()["observations"]
    assert t[0]["method"] == "page_parser" and t[0]["method_version"] == "page_parser|v1"
    assert c.post("/v1/observations:batch", json={"observations": rows * 11}, headers=h["bild"]).status_code == 413
