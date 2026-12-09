"""push-observations: facts -> snapshots (ISBN/ASIN x capture DATE) -> shared fact store.
Offline with httpx.MockTransport; one integration test against the real store when FS_TEST_DATABASE_URL is set."""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import httpx
import pytest

from conftest import ROOT
from bild_service.evidence import push_store as ps
from test_evidence import B1, B2, ev, run_all  # noqa: F401  (ev is a fixture)


class FakeStore:
    """Records calls; accepts everything except facts whose value is in `reject`."""
    def __init__(self, reject=(), status=200):
        self.calls, self.reject, self.status = [], set(reject), status

    def __call__(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content or b"{}")
        self.calls.append((request.method, request.url.path, body, request.headers.get("authorization")))
        if self.status != 200:
            return httpx.Response(self.status, json={"detail": "unknown or revoked token"})
        key = {"/v1/books": "books", "/v1/observations:batch": "observations", "/v1/coverage": "coverage"}[request.url.path]
        res = []
        for i, row in enumerate(body[key]):
            bad = key == "observations" and row["value"] in self.reject
            res.append({"index": i, "status": "rejected" if bad else "accepted",
                        **({"reason": "test rejection"} if bad else {"observation_id": i + 1})})
        return httpx.Response(200, json={"accepted": sum(r["status"] == "accepted" for r in res),
                                         "rejected": sum(r["status"] == "rejected" for r in res), "results": res})


@pytest.fixture
def evx(ev, monkeypatch):
    s, conn = ev
    run_all(s, conn, ["captures", "hashes", "ocr", "similarity", "filter", "observe"])
    s.feature_store_url, s.feature_store_allow_http = "http://store.test:8000", True
    monkeypatch.setenv(ps.TOKEN_ENV, "fs_testtoken")
    return s, conn


def client(fake):
    return httpx.Client(base_url="http://store.test:8000", transport=httpx.MockTransport(fake))


def test_dry_run_maps_facts_to_snapshots(evx):
    s, conn = evx
    r = ps.push(conn, s, dry_run=True)
    assert r["facts_to_send"] > 0 and r["left_out"]["process_marker"] > 0      # ocr_word_count stays home
    assert r["books_to_send"] == 3 and r["coverage_to_send"] == 3
    cap = dict(conn.execute("SELECT isbn13, capture_date FROM captures").fetchall())
    facts, _ = ps.select_facts(conn, s, "x")
    for _, f in facts:
        assert f["snapshot_date"] == cap[f["isbn13"]] and f["schema_version"] == "obs-contract-v2"
        assert f["asin"] and f["producer"] == "bild" and f["method_version"]
    img = next(f for _, f in facts if f["source_type"] == "vlbtix_image")
    assert img["source_id"].startswith(img["isbn13"] + "_img_") and img["section"]


def test_push_sends_once_and_records(evx):
    s, conn = evx
    fake = FakeStore()
    r = ps.push(conn, s, client=client(fake))
    paths = [c[1] for c in fake.calls]
    assert paths[0] == "/v1/books" and "/v1/observations:batch" in paths and paths[-1] == "/v1/coverage"
    assert all(c[3] == "Bearer fs_testtoken" for c in fake.calls)
    assert r["facts_accepted"] == r["facts_to_send"] and r["coverage_accepted"] == 3
    cov = next(c[2]["coverage"] for c in fake.calls if c[1] == "/v1/coverage")
    b1 = next(c for c in cov if c["isbn13"] == B1)
    assert b1["items_total"] == 3 and set(b1["sections"].values()) <= {"complete", "partial", "failed"}
    assert b1["gemini_mode"] == "not_run"
    fake2 = FakeStore()
    r2 = ps.push(conn, s, client=client(fake2))
    assert r2["facts_to_send"] == 0 and r2["books_to_send"] == 0 and r2["coverage_to_send"] == 0
    assert [c[1] for c in fake2.calls] == []                  # nothing new -> no calls


def test_rejected_rows_are_reported_and_can_be_retried(evx):
    s, conn = evx
    r = ps.push(conn, s, client=client(FakeStore(reject={"spitzentitel"})))
    assert r["facts_rejected"] >= 1 and Path(r["rejected_file"]).exists()
    assert ps.push(conn, s, dry_run=True)["facts_to_send"] == 0          # rejected rows are not resent by default
    r = ps.push(conn, s, client=client(FakeStore()), retry_rejected=True)
    assert r["facts_accepted"] >= 1 and r.get("facts_rejected", 0) == 0


def test_only_newest_version_per_image(evx):
    s, conn = evx
    row = dict(conn.execute("SELECT * FROM observations WHERE extraction_method='ocr_rule' AND attribute "
                            "<> 'ocr_word_count' LIMIT 1").fetchone())
    for mv, ts, key in (("lex-v0|ocr-v1", "2020-01-01T00:00:00+00:00", "old"),
                        ("lex-v9|ocr-v1", "2099-01-01T00:00:00+00:00", "new")):
        r = dict(row, observation_id=None, obs_key=row["obs_key"] + key, method_version=mv, created_at=ts)
        conn.execute(f"INSERT INTO observations({','.join(r)}) VALUES ({','.join('?' * len(r))})", list(r.values()))
    facts, skipped = ps.select_facts(conn, s, "x")
    versions = {f["method_version"] for _, f in facts if f["method"] == "ocr_rule"
                and f["source_id"] == row["source_id"]}
    assert versions == {"lex-v9|ocr-v1"} and skipped["older_version"] >= 1


def test_guards(evx, monkeypatch):
    s, conn = evx
    with pytest.raises(ps.StoreError, match="Token abgelehnt"):
        ps.push(conn, s, client=client(FakeStore(status=401)))
    s.feature_store_allow_http = False
    with pytest.raises(ps.StoreError, match="http"):
        ps.push(conn, s)
    s.feature_store_url = "https://user:pw@store.test"
    with pytest.raises(ps.StoreError, match="Passwort"):
        ps.push(conn, s)
    s.feature_store_url = ""
    with pytest.raises(ps.StoreError, match="feature_store_url"):
        ps.push(conn, s)
    s.feature_store_url, s.feature_store_allow_http = "http://store.test:8000", True
    monkeypatch.delenv(ps.TOKEN_ENV)
    with pytest.raises(ps.StoreError, match=ps.TOKEN_ENV):
        ps.push(conn, s, client=client(FakeStore()))


def test_transport_errors_retry_then_explain(evx):
    s, conn = evx
    n = {"calls": 0}

    def down(request):
        n["calls"] += 1
        raise httpx.ConnectError("refused")
    with pytest.raises(ps.StoreError, match="nicht erreichbar"):
        ps.push(conn, s, client=client(down), sleep=lambda x: None)
    assert n["calls"] == 4


def test_to_file_writes_jsonl(evx):
    s, conn = evx
    r = ps.push(conn, s, to_file=True)
    lines = Path(r["files"]["observations"]).read_text(encoding="utf-8").splitlines()
    assert len(lines) == r["facts_to_send"] and json.loads(lines[0])["schema_version"] == "obs-contract-v2"


# ------------------------------------------------------------------------------- against the real store
URL = os.environ.get("FS_TEST_DATABASE_URL")


@pytest.mark.skipif(not URL, reason="FS_TEST_DATABASE_URL not set")
def test_end_to_end_with_real_store(evx):
    pytest.importorskip("fastapi")
    import psycopg
    from fastapi.testclient import TestClient
    from psycopg.rows import dict_row
    from api_service.featurestore.api import create_app
    from api_service.featurestore.auth import create_token
    from api_service.featurestore.config import Config
    s, conn = evx
    with psycopg.connect(URL, autocommit=True) as pg:
        pg.execute("DROP SCHEMA public CASCADE; CREATE SCHEMA public;")
    with TestClient(create_app(Config(database_url=URL)), base_url="http://store.test:8000") as tc:
        with psycopg.connect(URL, row_factory=dict_row) as pg:
            tok = create_token(pg, "bild-test", ["read", "write:facts"], "bild")
            pg.commit()
        os.environ[ps.TOKEN_ENV] = tok
        r = ps.push(conn, s, client=tc)
        assert r["facts_accepted"] + r.get("facts_duplicate", 0) == r["facts_to_send"] and "facts_rejected" not in r
        asin = conn.execute("SELECT asin FROM books WHERE isbn13=?", (B1,)).fetchone()[0]
        h = {"Authorization": f"Bearer {tok}"}
        evd = tc.get(f"/v1/books/{asin}/evidence", params={"date": "2030-01-01"}, headers=h).json()
        assert evd["book"]["isbn13"] == B1 and "publisher_priority_label" in evd["facts"]
        assert evd["coverage"][0]["items_total"] == 3
        snaps = tc.get("/v1/snapshots", params={"isbn13": B2}, headers=h).json()["snapshots"]
        assert len(snaps) == 1 and snaps[0]["producer"] == "bild"
        assert ps.push(conn, s, client=tc)["facts_to_send"] == 0


# ------------------------------------------------------------------------------- push as the last step of extract-all
def test_extract_all_push_stage_is_off_by_default(ev):
    from bild_service.evidence.ocr import FakeEngine
    from bild_service.evidence.runner import run_extraction
    s, conn = ev
    r = run_extraction(conn, s, None, ocr_engine=FakeEngine())
    assert r["status"] == "completed" and "aus" in r["push"]["skipped"]


def test_extract_all_pushes_new_facts_automatically(ev, monkeypatch):
    from bild_service.evidence.ocr import FakeEngine
    from bild_service.evidence.runner import run_extraction
    s, conn = ev
    s.feature_store_url, s.feature_store_allow_http, s.feature_store_auto_push = "http://store.test:8000", True, True
    monkeypatch.setenv(ps.TOKEN_ENV, "fs_testtoken")
    fake = FakeStore()
    r = run_extraction(conn, s, None, ocr_engine=FakeEngine(), store_client=client(fake))
    assert r["status"] == "completed" and r["push"]["pushed"] is True
    assert r["push"]["facts_accepted"] == r["push"]["facts_to_send"] > 0
    r2 = run_extraction(conn, s, None, ocr_engine=FakeEngine(), store_client=client(FakeStore()))
    assert r2["push"]["facts_to_send"] == 0                           # nothing new -> nothing sent


def test_store_down_does_not_fail_the_extraction(ev, monkeypatch):
    from bild_service.evidence.ocr import FakeEngine
    from bild_service.evidence.runner import run_extraction
    s, conn = ev
    s.feature_store_url, s.feature_store_allow_http, s.feature_store_auto_push = "http://store.test:8000", True, True
    monkeypatch.setenv(ps.TOKEN_ENV, "fs_testtoken")
    monkeypatch.setattr(ps.time, "sleep", lambda x: None)

    def down(request):
        raise httpx.ConnectError("refused")
    r = run_extraction(conn, s, None, ocr_engine=FakeEngine(), store_client=client(down))
    assert r["status"] == "completed" and r["push"]["pushed"] is False and "nicht erreichbar" in r["push"]["error"]
    queued = ps.push(conn, s, dry_run=True)["facts_to_send"]
    assert queued > 0                                                  # still queued for the next run
    r = run_extraction(conn, s, ["push"], store_client=client(FakeStore()))
    assert r["push"]["facts_accepted"] == queued


def test_explicit_push_stage_runs_even_when_auto_push_is_off(evx):
    from bild_service.evidence.runner import run_extraction
    s, conn = evx
    assert s.feature_store_auto_push is False
    r = run_extraction(conn, s, ["push"], store_client=client(FakeStore()))
    assert r["push"]["pushed"] is True and r["push"]["facts_accepted"] > 0


def test_url_override_and_local_http(evx):
    s, conn = evx
    s.feature_store_allow_http = False
    fake = FakeStore()
    r = ps.push(conn, s, client=client(fake), url="http://127.0.0.1:8000")     # loopback: http is fine
    assert r["store"] == "http://127.0.0.1:8000" and r["facts_accepted"] > 0
    assert ps.push(conn, s, dry_run=True)["facts_to_send"] == r["facts_accepted"]   # other store: still to send
    with pytest.raises(ps.StoreError, match="http"):
        ps.check_url(s, "http://teammate-pc:8000")


def test_token_with_line_break_is_explained(evx, monkeypatch):
    s, conn = evx
    monkeypatch.setenv(ps.TOKEN_ENV, "fs_abc\nfs_def")
    with pytest.raises(ps.StoreError, match="Zeilenumbrüche"):
        ps.push(conn, s, client=client(FakeStore()))


def test_gemini_facts_get_image_url_and_resend_all(evx):
    """Gemini answers are stored without the image URL; the push fills it (like OCR facts). --resend-all forgets
    what was sent to a store (after serve-local --reset)."""
    s, conn = evx
    img = conn.execute("SELECT isbn13, image_id, sha256, source_url, downloaded_at FROM images LIMIT 1").fetchone()
    conn.execute("INSERT INTO observations(obs_key, logical_key, isbn13, sha256, image_id, source_type, attribute, "
                 "value_json, extraction_method, method_version, created_at) VALUES "
                 "('g1','g1',?,?,?,'vlbtix_image','campaign_mention','\"campaign\"','gemini','m|obs-v3','2026-12-04')",
                 (img["isbn13"], img["sha256"], img["image_id"]))
    conn.commit()
    r = ps.push(conn, s, client=client(FakeStore()))
    g = conn.execute("SELECT source_url, collected_at FROM observations WHERE obs_key='g1'").fetchone()
    assert tuple(g) == (img["source_url"], img["downloaded_at"]) and r["facts_accepted"] > 0
    assert ps.push(conn, s, client=client(FakeStore()))["facts_to_send"] == 0
    r3 = ps.push(conn, s, client=client(FakeStore()), resend_all=True)
    assert r3["sent_records_forgotten"] == r["facts_accepted"] and r3["facts_accepted"] == r["facts_accepted"]


def test_page_link_text_is_never_sent_as_title(evx):
    s, conn = evx
    conn.execute("UPDATE books SET title='Zum Premium-Zugang' WHERE isbn13=?", (B1,))
    books = {b["isbn13"]: b for b in ps.build_books(conn, {B1, B2})}
    assert books[B1]["title"] is None and books[B2]["title"]
