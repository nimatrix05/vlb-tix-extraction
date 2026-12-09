"""api_service.runs: a GET request starts run-book for one book and returns its facts as JSON.
Synthetic only: VLB-TIX, OCR and Gemini are faked (no network, no paid calls), nothing is pushed."""
from __future__ import annotations

import json
import threading
import time
from pathlib import Path

import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

from api_service.__main__ import build_parser, main  # noqa: E402
from bild_service.evidence.ocr import FakeEngine  # noqa: E402
from api_service.runs import Registry, create_app  # noqa: E402
from test_runbook import A, E, HIT, TODAY, Discover  # noqa: E402
from test_testbook import FakeGemini, tproj  # noqa: E402,F401  (tproj is a fixture)

TOKEN = "t" * 24
H = {"Authorization": f"Bearer {TOKEN}"}


def fakes(searcher=None, disc=None, gem=None):
    return {"searcher": searcher or (lambda st, q: [HIT]), "discoverer": disc or Discover(), "today": TODAY,
            "extraction_kwargs": {"ocr_engine": FakeEngine(), "gemini_client": gem or FakeGemini()}}


@pytest.fixture
def api(tproj):  # noqa: F811
    s, conn = tproj
    reg = Registry(s, run_kwargs=fakes())
    return s, conn, reg, TestClient(create_app(s, registry=reg, token=TOKEN))


def entries(doc):
    return [e for src in doc["sources"] for f in src["findings"] for e in f["found_by"]]


def test_token_needed_except_health(api):
    s, conn, reg, c = api
    assert c.get("/v1/health").json() == {"status": "ok", "running": None}
    assert c.get(f"/v1/run-book?asin={A}").status_code == 401
    assert c.get(f"/v1/run-book?asin={A}", headers={"Authorization": "Bearer wrong"}).status_code == 401
    assert c.get("/v1/runs", headers={"Authorization": "Bearer wrong"}).status_code == 401
    assert not reg.runs                                                      # nothing started


def test_get_with_asin_runs_the_workflow_and_returns_facts_json(api):
    s, conn, reg, c = api
    r = c.get(f"/v1/run-book?asin={A}&wait=true", headers=H)
    assert r.status_code == 200
    d = r.json()
    assert d["status"] == "extracted" and d["how"] == "started" and d["isbn13"] == E and d["asin"] == A
    assert d["steps"]["visit"]["done"] and d["steps"]["extraction"]["gemini"]["mode"] == "off"   # OCR only
    doc = d["katalogprodukt"]
    assert doc["schema_version"] == "katalogprodukt-v2" and doc["product"]["isbn13"] == E
    es = entries(doc)
    assert es and {e["extraction_method"] for e in es} <= {"ocr_rule", "page_structure"}
    new = d["new_in_this_run"]
    assert new["facts"] == len(new["obs_keys"]) > 0 and set(new["obs_keys"]) <= {e["obs_key"] for e in es}
    assert new["processing_notes"] >= 1                                      # e.g. ocr_word_count, as checks
    # saved locally, written to the run folder, nothing pushed to the fact store
    assert conn.execute("SELECT COUNT(*) FROM observations WHERE isbn13=?", (E,)).fetchone()[0] > 0
    assert Path(d["files"]["katalog_json"]).is_file() and Path(d["files"]["run"]).is_file()
    assert not conn.execute("SELECT name FROM sqlite_master WHERE name='store_push_facts'").fetchone() or \
        conn.execute("SELECT COUNT(*) FROM store_push_facts").fetchone()[0] == 0
    # the run can be read again, also after a restart (from its file)
    assert c.get(f"/v1/runs/{d['run_id']}", headers=H).json()["katalogprodukt"] == doc
    fresh = TestClient(create_app(s, registry=Registry(s), token=TOKEN))
    assert fresh.get(f"/v1/runs/{d['run_id']}", headers=H).json()["status"] == "extracted"
    # a repeated GET does not start the book again; force=true does (and finds nothing new)
    again = c.get(f"/v1/run-book?asin={A}&wait=true", headers=H).json()
    assert again["how"] == "reused" and again["run_id"] == d["run_id"]
    forced = c.get(f"/v1/run-book?asin={A}&wait=true&force=true", headers=H).json()
    assert forced["run_id"] != d["run_id"] and forced["status"] == "extracted"
    assert forced["new_in_this_run"]["facts"] == 0 and forced["steps"]["visit"]["done"] is False   # visited today
    assert [x["run_id"] for x in c.get("/v1/runs", headers=H).json()["runs"]] == [d["run_id"], forced["run_id"]]


def test_gemini_only_when_confirmed(tproj):  # noqa: F811
    s, conn = tproj
    gem = FakeGemini()
    c = TestClient(create_app(s, registry=Registry(s, run_kwargs=fakes(gem=gem)), token=TOKEN))
    d = c.get(f"/v1/run-book?isbn={E}&gemini=confirmed&wait=true", headers=H).json()
    assert d["status"] == "extracted" and gem.calls > 0
    found = {(e["extraction_method"], f["attribute"]) for src in d["katalogprodukt"]["sources"]
             for f in src["findings"] for e in f["found_by"]}
    assert ("gemini", "advertising_channel") in found
    assert c.get(f"/v1/run-book?isbn={E}&gemini=yes", headers=H).status_code == 422


def test_title_search_one_hit_taken_several_must_be_picked(tproj):  # noqa: F811
    s, conn = tproj
    two = [HIT, HIT | {"ean": "9783499000003", "title": "Testtitel (Taschenbuch)"}]
    c = TestClient(create_app(s, registry=Registry(s, run_kwargs=fakes(searcher=lambda st, q: two)), token=TOKEN))
    d = c.get("/v1/run-book?title=Testtitel&author=Autorin&wait=true", headers=H).json()
    assert d["status"] == "choose" and [h["pick"] for h in d["hits"]] == [1, 2] and "pick=N" in d["error"]
    assert not conn.execute("SELECT 1 FROM books WHERE isbn13=?", (E,)).fetchone()          # nothing changed
    d = c.get("/v1/run-book?title=Testtitel&author=Autorin&pick=1&wait=true", headers=H).json()
    assert d["status"] == "extracted" and d["isbn13"] == E
    one = TestClient(create_app(s, registry=Registry(s, run_kwargs=fakes()), token=TOKEN))
    assert one.get("/v1/run-book?title=Testtitel&wait=true&force=true", headers=H).json()["status"] == "extracted"


def test_one_run_at_a_time_and_same_book_not_twice(tproj):  # noqa: F811
    s, conn = tproj
    gate = threading.Event()

    def slow(conn_, s_, **kw):
        gate.wait(10)
        return {"status": "extracted", "isbn13": None, "finished_at": "x"}

    reg = Registry(s, runner=slow)
    c = TestClient(create_app(s, registry=reg, token=TOKEN))
    r1 = c.get(f"/v1/run-book?asin={A}", headers=H)
    assert r1.status_code == 202 and r1.json()["status"] == "running" and r1.json()["poll"].endswith(r1.json()["run_id"])
    r2 = c.get(f"/v1/run-book?asin={A}", headers=H)
    assert r2.json()["run_id"] == r1.json()["run_id"] and r2.json()["how"] == "running"
    r3 = c.get("/v1/run-book?asin=3498007122", headers=H)
    assert r3.status_code == 409 and r1.json()["run_id"] in r3.json()["detail"]
    assert c.get("/v1/health").json()["running"] == r1.json()["run_id"]
    gate.set()
    for _ in range(100):
        if c.get(f"/v1/runs/{r1.json()['run_id']}", headers=H).json()["status"] != "running":
            break
        time.sleep(0.05)
    assert c.get(f"/v1/runs/{r1.json()['run_id']}", headers=H).json()["status"] == "extracted"


def test_expired_login_and_bad_requests(tproj):  # noqa: F811
    s, conn = tproj
    disc = Discover(stopped="not logged in - run vlbtix-login")
    c = TestClient(create_app(s, registry=Registry(s, run_kwargs=fakes(disc=disc)), token=TOKEN))
    d = c.get(f"/v1/run-book?asin={A}&wait=true", headers=H).json()
    assert d["status"] == "needs_login" and "katalogprodukt" not in d and "vlbtix-login" in d["steps"]["error"]
    for q in ("", f"asin={A}&isbn={E}", "asin=123", "isbn=12345", "author=X", f"asin={A}&pick=1", f"asin={A}&pick=0"):
        assert c.get(f"/v1/run-book?{q}", headers=H).status_code == 422, q
    for rid in ("nope", "..%2F..%2Fconfig", "rb-20261208-120000-abcdef"):
        assert c.get(f"/v1/runs/{rid}", headers=H).status_code == 404
    e_book = c.get("/v1/run-book?asin=B0TESTTEST&wait=true", headers=H).json()       # not an ISBN, not on the list
    assert e_book["status"] == "failed" and "keine ISBN-10" in e_book["error"]


def test_serve_needs_a_token(tproj, monkeypatch):  # noqa: F811
    from api_service.runs import serve
    s, conn = tproj
    monkeypatch.delenv("RUN_API_TOKEN", raising=False)
    with pytest.raises(ValueError, match="RUN_API_TOKEN"):
        serve(s)
    monkeypatch.setenv("RUN_API_TOKEN", "short")
    with pytest.raises(ValueError, match="mindestens 16"):
        serve(s)
    a = build_parser().parse_args(["runs", "--port", "8005"])
    assert a.cmd == "runs" and a.port == 8005
    assert build_parser().parse_args(["runs"]).port == 8001
    assert main(["runs", "--root", str(s.root)]) == 1                    # no token: short error, no server


def test_api_service_is_separate_from_the_workflow():
    """The workflow has no HTTP code and never imports the API; the API only calls the workflow."""
    import re
    from conftest import ROOT
    src = ROOT / "src"
    for f in (src / "bild_service").rglob("*.py"):
        assert not re.search(r"^\s*(from|import)\s+(api_service|fastapi|uvicorn)\b", f.read_text(encoding="utf-8"),
                             re.M), f
    for f in (src / "api_service" / "featurestore").rglob("*.py"):           # fact store: no workflow code
        assert not re.search(r"^\s*(from|import)\s+bild_service\b", f.read_text(encoding="utf-8"), re.M), f
    assert not any((src / "pipeline").rglob("*.py")), "delete the old folder src\\pipeline (now src\\bild_service)"


def test_run_file_has_no_token(api):
    s, conn, reg, c = api
    d = c.get(f"/v1/run-book?asin={A}&wait=true", headers=H).json()
    assert TOKEN not in Path(d["files"]["run"]).read_text(encoding="utf-8")
    assert TOKEN not in json.dumps(d)


# ------------------------------------------------------------------------------------------------ DB service
def test_db_send_after_a_run_and_on_request(tproj, monkeypatch):  # noqa: F811
    import httpx
    from test_db_service import KEY, FakeService
    s, conn = tproj
    for v in ("BAI_URL", "BAI_ALLOW_HTTP", "BILD_CONTAINER"):
        monkeypatch.delenv(v, raising=False)
    monkeypatch.setenv("BAI_KEY_BILD_EXTRAKTION", KEY)
    svc = FakeService()
    reg = Registry(s, run_kwargs=fakes(), db_kwargs={"transport": httpx.MockTransport(svc), "sleep": lambda _: None})
    c = TestClient(create_app(s, registry=reg, token=TOKEN))
    d = c.get(f"/v1/run-book?asin={A}&wait=true", headers=H).json()             # default: nothing to the DB
    assert d["status"] == "extracted" and "db_service" not in d and not svc.calls
    d = c.get(f"/v1/run-book?asin={A}&wait=true&force=true&db=send", headers=H).json()
    db = d["db_service"]
    assert db["status"] == "IMPORTED" and db["isbn13"] == E and db["submission_id"]
    assert db["idempotency_key"] == f"bild_{d['run_id']}_{E}" and KEY not in json.dumps(d)
    assert [e["payload"]["product"]["isbn13"] for e in svc.envelopes] == [E]
    # a book already in the local database, without a new run: unchanged -> not sent again; force -> sent
    assert c.get(f"/v1/db-send?isbn={E}").status_code == 401
    r = c.get(f"/v1/db-send?isbn={E}", headers=H)
    assert r.status_code == 200 and r.json()["status"] == "UNCHANGED" and len(svc.envelopes) == 1
    assert c.get(f"/v1/db-send?asin={A}&force=true", headers=H).json()["status"] == "IMPORTED"
    assert c.get("/v1/db-send?isbn=9783498007126", headers=H).status_code == 404     # not in the local database
    for q in ("", f"isbn={E}&asin={A}", "asin=12", "isbn=123"):
        assert c.get(f"/v1/db-send?{q}", headers=H).status_code == 422, q
    monkeypatch.delenv("BAI_KEY_BILD_EXTRAKTION")
    r = c.get(f"/v1/db-send?isbn={E}&force=true", headers=H)
    assert r.status_code == 502 and "BAI_KEY_BILD_EXTRAKTION" in r.json()["error"]
